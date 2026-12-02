"""Owner-reviewed calendar window moves, persisted before Calendar writes."""
from datetime import datetime, timedelta
from hashlib import sha256
from html import escape
import re
from uuid import uuid4

from .ai import AIError, ReplanOutput
from .google_calendar import CalendarError
from .learning_calendar import find_slot, overlaps
from .study_reflow import bounds, movable, apply, reconcile, ReflowReviewError
from .task_actions import task_fields
from .temporal_constraints import literal_weekday_conflict
from .replan_time import booking_locked, request
from .task_timing import task_sort_key
from .backward_planning import reserved_windows
from .planning_holds import windows as held_windows


def cancel_request(text):
    return bool(re.fullmatch(r'\s*(?:/cancel(?:@[A-Za-z0-9_]+)?|取消(?:剛才|刚才)?(?:那個|那个|這次|这次)?(?:調整|调整|改排|提案)?|cancel(?:\s+(?:this|that|the))?(?:\s+(?:change|proposal|adjustment))?)(?:[，,]\s*原行程不要動)?[。.!！]?\s*',text or '',re.I))


def key(chat_id):
    return f'replan:chat:{chat_id}'


def revoke_pending(db, chat_id, previous):
    """New constraints revoke the old approval before any external parsing."""
    if not previous or previous.get('status') != 'pending':
        return True
    current = db.mutate_task_action_state(key(chat_id), lambda old:
        {**old, 'status': 'editing'} if old and old.get('token') == previous['token']
        and old.get('status') == 'pending' else old)
    return bool(current and current.get('token') == previous['token'] and current.get('status') == 'editing')


def card(state):
    if state.get('task_slot'):
        from .task_slot import card as slot_card
        return slot_card(state)
    if state.get('ordered_sequence'):
        from .sequence_replan import card as ordered_card
        return ordered_card(state)
    start_label = state['start'][:16].replace('T', ' ')
    end_label = state['end'][11:16] if state['start'][:10] == state['end'][:10] else state['end'][:16].replace('T', ' ')
    lines = ['<b>行程調整提案</b>', f"範圍：{escape(start_label)} → {escape(end_label)}"]
    if state.get('task_reflow'):
        lines.append(f"預計移動 {len(state['calendar_moves'])} 項任務。")
        lines.extend('未能改排：' + escape(line) for line in state.get('unscheduled', []))
    if state.get('focus_reservation'):lines.append('保留給：'+escape(state['focus_reservation']['title']))
    if state.get('focus_task'):lines.append('這是專注時段保留，不會標記任務完成；原有目標工作時段保留。')
    if state.get('owner_window'):lines.append(f"工作會限制在這個範圍，間隔休息 {state.get('break_minutes',0)} 分鐘。")
    for rest in state.get('revision_breaks',[]):lines.append(f"短休息：{rest['start'][11:16]}–{rest['end'][11:16]}")
    blocked = state.get('blocked_events', [])
    if blocked:
        lines += ['', '<b>Still occupied</b>',
                  'These activities stay in place. Allow moves only the movable activities below.']
        lines += [escape(item['description']) for item in blocked]
    for move in state['calendar_moves']:
        if move.get('already_started'):
            lines += ['', 'Already started; progress is unknown. Original duration kept.']
        lines += ['', '<b>' + escape(move['title']) + '</b>',
                  f"{move['old_start'][:16].replace('T', ' ')}–{move['old_end'][11:16]}",
                  f"→ {move['start'][:16].replace('T', ' ')}–{move['end'][11:16]}"]
    for item in state.get('revision_additions', []):
        lines += ['', '<b>' + escape(item['title']) + '</b>',
                  f"New session: {item['start'][:16].replace('T', ' ')}–{item['end'][11:16]} · {item['minutes']} minutes"]
    if state.get('revision_additions'):
        lines += ['', 'Unfinished chapters remain open. New sessions enter the existing booking workflow after Allow.']
    lines += ['', 'Nothing changes until Allow.']
    token = state['token']
    from .sequence_replan import text_messages
    messages = text_messages(lines)
    for message in messages:
        message['replan_preview_token'] = token
    messages[-1].update(replan_token=token, reply_markup={'inline_keyboard': [[
        {'text': action.title(), 'callback_data': f'replan:{action}:{token}'}
        for action in ('allow', 'edit', 'cancel')]]})
    return {'messages': messages}


def task_reflow_result(lines):
    from .sequence_replan import text_messages
    messages = text_messages(lines)
    if len(messages) == 1:
        return messages[0]['text']
    return {'messages': [{'text': part['text'], 'task_reflow_result': True} for part in messages]}


def bind(db, chat_id, message_id, message):
    token = message.get('replan_token') or message.get('replan_preview_token')
    if token:
        db.mutate_task_action_state(key(chat_id), lambda old: {**old,
            'preview_message_ids': list(dict.fromkeys([*old.get('preview_message_ids', []), message_id])),
            **({'message_id': message_id} if message.get('replan_token') else {})}
                                    if old and old.get('token') == token else old)


def clears_all_day_tomorrow(instruction):
    return bool(re.fullmatch(
        r"\s*(?:幫我|帮我)?\s*(?:清空|騰出|腾出|空出)\s*(?:明天|明日)\s*"
        r"(?:整天|全天)\s*的?\s*(?:所有|全部)?\s*(?:行程|安排|活動|活动)"
        r"(?:[，,。]\s*(?:我有|我要|因為|因为).+)?[。！!]?[\s]*",
        instruction,
    ))


def explicit_window(instruction, now):
    """Resolve a complete, explicit request without model ambiguity."""
    if clears_all_day_tomorrow(instruction):
        start = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        return ReplanOutput(actionable=True, start=start.isoformat(), end=end.isoformat(),
                            destination_start=end.isoformat())
    normalized = re.sub(r"\s+", "", instruction)
    if re.search(r'(?:今天|今日)下午.*(?:留給|留给).{1,120}(?:準備|准备)',instruction,re.I):
        start=max(now,now.replace(hour=13,minute=0,second=0,microsecond=0))
        end=now.replace(hour=18,minute=0,second=0,microsecond=0)
        return ReplanOutput(actionable=True,start=start.isoformat(),end=end.isoformat(),destination_start=end.isoformat())
    if re.fullmatch(r"(?:幫我)?(?:清空|騰出|空出)(?:今天晚上|今晚)(?:的)?(?:所有)?(?:行程|事情|安排|活動)?[。！!]?", normalized):
        start = max(now, now.replace(hour=18, minute=0, second=0, microsecond=0))
        end = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return ReplanOutput(actionable=True, start=start.isoformat(), end=end.isoformat(),
                            destination_start=end.isoformat())
    if re.fullmatch(
            r"(?:清空|騰出|空出)今天下午(?:的)?(?:所有)?(?:行程|事情|安排|活動)[。！!]?",
            normalized):
        start = max(now, now.replace(hour=13, minute=0, second=0, microsecond=0))
        end = now.replace(hour=18, minute=0, second=0, microsecond=0)
        return ReplanOutput(actionable=True, start=start.isoformat(), end=end.isoformat(),
                            destination_start=end.isoformat())
    match = re.fullmatch(
        r"(?:清空|騰出|空出)今天(?:從)?(?:現在|目前)到(?:今天)?"
        r"(上午|中午|下午|晚上)([0-9一二三四五六七八九十兩]{1,3})點"
        r"(半|[0-9一二三四五六七八九十兩]{1,3}分)?(?:之?前)?(?:的)?(?:所有)?(?:行程|事情|安排|活動)[。！!]?",
        normalized)
    if not match:
        return None
    def number(text):
        if text.isdigit():
            return int(text)
        digits = {'一': 1, '二': 2, '兩': 2, '三': 3, '四': 4, '五': 5,
                  '六': 6, '七': 7, '八': 8, '九': 9}
        if '十' in text:
            if not re.fullmatch(r'[一二三四五六七八九兩]?十[一二三四五六七八九]?', text):
                return -1
            left, right = text.split('十', 1)
            return (digits.get(left, 1) if left else 1) * 10 + digits.get(right, 0)
        return digits.get(text, -1)
    hour = number(match[2])
    minute = 30 if match[3] == '半' else number(match[3][:-1]) if match[3] else 0
    if not 1 <= hour <= 12 or not 0 <= minute < 60 or (match[1] == '中午' and hour != 12) or (match[1] == '晚上' and hour == 12):
        return ReplanOutput(actionable=False, start=None, end=None, destination_start=None)
    if match[1] in {'下午', '晚上'} and hour != 12:
        hour += 12
    elif match[1] == '上午' and hour == 12:
        hour = 0
    end = now.replace(hour=hour, minute=minute, second=0, microsecond=0).isoformat()
    return ReplanOutput(actionable=True, start=now.isoformat(), end=end, destination_start=end)


async def preview(planner, chat_id, instruction, update_id, now=None, *, focus_task=None, focus_window=None, task_reflow=None):
    now = (now or datetime.now(planner.settings.tz)).astimezone(planner.settings.tz)
    db, config = planner.db, planner.settings
    previous = db.get_task_action_state(key(chat_id))
    token = sha256(f'replan:{chat_id}:{update_id}'.encode()).hexdigest()[:32]
    if previous and previous.get('status') == 'creating':
        return 'A calendar change needs recovery. Use Allow on its existing card before replanning.'
    if previous and previous.get('token') == token:
        return card(previous)
    if not revoke_pending(db, chat_id, previous):
        return 'The previous review changed. Check its current result before requesting a replacement.'
    conflict = literal_weekday_conflict(instruction, now.astimezone(config.tz))
    if conflict:
        return conflict
    task_reflow = task_reflow or request(instruction, now)
    if previous and previous.get('status') == 'editing' and previous.get('task_reflow') and not task_reflow:
        return '請重新指定完整的任務改排指令與範圍。原提案已暫停。'
    mode, requested = task_reflow or (None, None)
    horizon = now + timedelta(days=7)
    if mode:
        if not requested:
            return "無法確定時段的起訖。請提供可核對的時間，例如「明天 17:00–20:00」。行程沒有變更。"
        start, end = requested
        if end <= now or start >= end or start >= horizon or end > horizon:
            return f"指定範圍 {start:%m/%d %H:%M}–{end:%m/%d %H:%M} 已過或超出七天排程範圍。行程沒有變更。"
    try:
        output = (ReplanOutput(actionable=True, start=max(now, start).isoformat(),
                    end=end.isoformat(), destination_start=(start if mode == 'batch' else now).isoformat())
                  if mode else None) or (ReplanOutput(actionable=True, start=focus_window[0].isoformat(), end=focus_window[1].isoformat(), destination_start=focus_window[1].isoformat()) if focus_window else explicit_window(instruction, now)) or await planner.ai.parse_replan(instruction, now,
            {k: previous[k] for k in ('start', 'end', 'destination_start')} if previous and previous.get('status') == 'editing' else None)
        if not output.actionable:
            raise ValueError
        start, end, destination = [datetime.fromisoformat(v) for v in (output.start, output.end, output.destination_start)]
        if any(t.tzinfo is None for t in (start, end, destination)):
            raise ValueError
        start, end, destination = [t.astimezone(config.tz) for t in (start, end, destination)]
        if end <= now:
            return f'The cutoff {end:%H:%M} has passed; it is now {now:%H:%M}. Choose a future window. Nothing changed.'
        if not now - timedelta(minutes=2) <= start < end <= now + timedelta(days=7) or (not mode and (destination < end or destination >= horizon)):
            raise ValueError
    except AIError:
        return '目前無法解析改排要求，沒有調整行程。請稍後重試。'
    except (ValueError, TypeError, OverflowError):
        return '想空出哪個時段？例如「今天現在到下午三點」。沒有調整行程。'
    if mode:
        start = requested[0]
    await planner.calendar.verify_owner()
    events = (await planner.calendar.agenda(now, horizon, deduplicate=False) if mode
              else await planner.calendar.agenda(now, horizon))
    tasks = {t['id']: t for t in db.list_open_tasks()}
    states = {i: planner.get(i) for i in tasks}
    focus=re.search(r'(?:留給|留给)\s*(.{1,100}?(?:準備|准备))',instruction,re.I)
    focus_title = focus_task["title"] if focus_task else focus[1].strip() if focus else None
    if focus_task and (focus_task["id"] not in tasks or task_fields(tasks[focus_task["id"]]) != task_fields(focus_task)):
        return "指定任務已變更，請重新確認。沒有調整行程。"
    study_only=bool(focus_task) or bool(re.search(r'讀書計畫|读书计划|學習計畫|学习计划|讀書安排|study plans?',instruction,re.I))
    selected, fixed, blocked = [], [], []
    focus_kept = []
    states_by_event = {s['event_id']: i for i, s in states.items() if s and s.get('event_id')}
    for event in events:
        if event.get('status') == 'cancelled':
            continue
        window = bounds(event, config.tz)
        if not overlaps(start, end, [window]):
            if event.get('transparency') != 'transparent':
                fixed.append(window)
            continue
        linked = states_by_event.get(event['id']) if event.get('_calendar_id', '').casefold() in {
            config.calendar_id.casefold(), config.calendar_account.casefold(), 'primary'} else None
        props = event.get('extendedProperties', {}).get('private', {})
        eligible = movable(event, config, now, allow_started=linked is not None, task_id=linked, study_state=states.get(linked)) and (not study_only or linked is not None)
        if linked is not None or props.get('chronosTask'):
            saved = states.get(linked) or {}
            eligible = (eligible and saved.get('status') == 'scheduled'
                and props.get('chronosTask') == str(linked) and props.get('chronosToken') == saved.get('token')
                and not saved.get('pending_reschedule')
                and window == tuple(datetime.fromisoformat(saved[k]) for k in ('start', 'end')))
        if mode:
            eligible = eligible and linked is not None and not booking_locked(event, states[linked])
            if mode == 'batch' and window[0] < max(start, now):
                eligible = False
        if eligible and focus_task and linked == focus_task["id"]:
            fixed.append(window)
            focus_kept.append({"event_id":event["id"], "etag":event.get("etag"), "calendar_id":event.get("_calendar_id", ""), "old_start":window[0].isoformat(), "old_end":window[1].isoformat()})
            continue
        if not eligible:
            reasons = []
            if mode and linked is not None and booking_locked(event, states[linked]):
                reasons.append('已鎖定')
            if window[1] <= now:
                reasons.append('activity has ended')
            elif window[0] <= now and linked is None:
                reasons.append('already started and is not a verified study booking')
            if event.get('recurringEventId') or event.get('recurrence'):
                reasons.append('recurring activity')
            if event.get('attendees') or event.get('attendeesOmitted'):
                reasons.append('shared activity')
            if not event.get('start', {}).get('dateTime'):
                reasons.append('all-day activity')
            reason = ', '.join(reasons) or 'ownership, course constraints, or study records could not be verified'
            description = f"{event.get('summary', 'Untitled activity')[:120]} ({window[0]:%H:%M}–{window[1]:%H:%M}): {reason}"
            blocked.append({'event_id': event['id'], 'calendar_id': event.get('_calendar_id', ''),
                'etag': event.get('etag'), 'old_start': window[0].isoformat(), 'old_end': window[1].isoformat(),
                'description': description})
            if event.get('transparency') != 'transparent':
                fixed.append(window)
        else:
            selected.append((event, window, linked))
    if focus_task and blocked:
        return "無法將整個下午留給這項任務，以下固定活動會保留：\n" + "\n".join(item["description"] for item in blocked) + "\n沒有調整行程。"
    open_batch = mode == 'batch' and bool(re.search(r'未完成', instruction))
    if not selected and not focus_title and not open_batch:
        if mode:
            label = f"{start:%m/%d %H:%M}–{end:%m/%d %H:%M}"
            return task_reflow_result([f"{label} 沒有可改排的 Chronos 任務。",
                                       *(item['description'] for item in blocked)])
        if blocked:
            return 'The window cannot be fully freed. These activities cannot be moved automatically:\n' + \
                '\n'.join(item['description'] for item in blocked) + '\nNothing changed.'
        return 'No activities need moving in this window. Nothing changed.'
    if not mode and len(selected) > 5:
        return 'At most five activities can be moved at once. Choose a smaller window. Nothing changed.'
    reservations = [(datetime.fromisoformat(s['start']), datetime.fromisoformat(s['end']))
                    for s in states.values() if s and s.get('start') and s.get('status') == 'creating']
    policy = db.get_task_action_state('learning:course-calendar-policy')
    budgets, buckets = {}, {}
    for i in range(8):
        day = (now + timedelta(days=i)).date().isoformat()
        bucket = dict(db.get_task_action_state('learning:day:' + day) or {})
        for _, _, linked in selected:
            if linked is not None and not mode:
                bucket.pop(states[linked]['token'], None)
        budgets[day] = sum(bucket.values())
        buckets[day] = bucket
    moves, unscheduled, additions = [], [], []
    if open_batch:
        for task_id, task in tasks.items():
            booking = states[task_id] or {}
            if not booking or booking.get('status') in {'queued', 'idle', 'no_slot', 'needs_replan'}:
                if not booking_locked({}, booking):
                    selected.append((None, None, task_id))
    if mode:
        fixed.extend([*reserved_windows(db), *held_windows(db)])
    selected.sort(key=(lambda row: task_sort_key(tasks[row[2]], config.tz)) if mode
                  else (lambda row: row[1][0]))
    unchanged_originals = {event['id']: old for event, old, _ in selected if event}
    for event, old, linked in selected:
        task = tasks[linked] if linked is not None else {}
        if old:
            minutes = int((old[1] - old[0]).total_seconds() / 60)
        else:
            booking = states[linked] or {}
            minutes = (booking.get('requested_minutes') or booking.get('minutes')
                       or (task.get('timing') or {}).get('estimated_minutes'))
            if not isinstance(minutes, int) or not 10 <= minutes <= 180:
                unscheduled.append(f"{task['title'][:120]}（尚無可用的任務工時）")
                continue
        if old and old[1] - old[0] != timedelta(minutes=minutes):
            return 'An activity has an unsupported duration. Nothing changed.'
        excluded = [(start, end)] if mode != 'batch' else []
        originals = []
        if mode and old:
            unchanged_originals.pop(event['id'])
            day = old[0].date().isoformat()
            old_load = buckets.get(day, {}).get(states[linked]['token'], 0)
            budgets[day] -= old_load
        if mode:
            originals = list(unchanged_originals.values())
        lower = max(now, destination) if mode == 'batch' else destination
        slot = find_slot(task, now, [*fixed, *excluded, *originals], reservations, config, minutes,
                         budgets, policy, window=(lower, horizon))
        if mode and (not slot or slot == old):
            if old:
                fixed.append(old)
                day = old[0].date().isoformat()
                budgets[day] += old_load
            if not slot:
                unscheduled.append(f"{task['title'][:120]}（截止前沒有符合排程限制的空檔" + ('，保留原安排）' if old else '）'))
            continue
        if not slot:
            return f"No slot meets the deadline, timetable, and daily limit: {event.get('summary', 'Activity')}. Nothing changed."
        fixed.append(slot)
        if linked is not None:
            day = slot[0].date().isoformat()
            budgets[day] = budgets.get(day, 0) + minutes
        if event is None:
            additions.append({'task_id': linked, 'task_snapshot': task_fields(task), 'title': task['title'][:120],
                              'start': slot[0].isoformat(), 'end': slot[1].isoformat(), 'minutes': minutes,
                              'token': sha256(f'{token}:{linked}'.encode()).hexdigest()[:32]})
            continue
        moves.append({'event_id': event['id'], 'etag': event['etag'], 'title': event.get('summary', 'Activity')[:100],
            'task_id': linked, 'task_token': states[linked]['token'] if linked is not None else None,
            'task_snapshot': task_fields(task) if linked is not None else None,
            'old_start': old[0].isoformat(), 'old_end': old[1].isoformat(),
            'already_started': old[0] <= now,
            'start': slot[0].isoformat(), 'end': slot[1].isoformat()})
    if mode and not moves and not additions:
        label = f"{start:%m/%d %H:%M}–{end:%m/%d %H:%M}"
        keep = ['未能改排：' + line for line in unscheduled]
        keep += [item['description'] for item in blocked]
        return task_reflow_result([f"{label} 未移動任務。", *keep])
    state = {'task_reflow': mode, 'unscheduled': unscheduled, 'status': 'pending', 'token': token, 'chat_id': chat_id, 'start': start.isoformat(),
             'end': end.isoformat(), 'destination_start': destination.isoformat(), 'calendar_moves': moves,
             'blocked_events': blocked, 'focus_kept':focus_kept,
             'revision_additions': additions,
             'revision_states': {str(item['task_id']): states[item['task_id']] for item in additions},
             'focus_reservation': {'start':start.isoformat(),'end':end.isoformat(),'title':focus_title,'chat_id':chat_id} if focus_title else None,
             'focus_task': {'id':focus_task['id'],'snapshot':task_fields(focus_task)} if focus_task else None,
             'window_replan': True, 'minutes': 0, 'expires_at': (now + timedelta(hours=2)).isoformat()}
    def save(old):
        return old if old and old.get('status') == 'creating' else state
    saved = db.mutate_task_action_state(key(chat_id), save)
    return card(saved) if saved.get('token') == token else 'Another calendar change is in progress. Retry later.'


async def callback(planner, chat_id, message_id, token, action, now=None):
    now = now or datetime.now(planner.settings.tz)
    db = planner.db
    if action=='release':
        from .planning_holds import release
        return release(db,chat_id,token)
    existing = db.get_task_action_state(key(chat_id)) or {}
    if existing.get('task_slot') and existing.get('token') == token:
        from .task_slot import callback as slot_callback
        return await slot_callback(planner, chat_id, message_id, token, action, now)
    if existing.get('ordered_sequence') and existing.get('token') == token:
        from .sequence_replan import callback as ordered_callback
        return await ordered_callback(planner, chat_id, message_id, token, action, now)
    def claim(old):
        if not old or old.get('token') != token or old.get('message_id') != message_id:
            return old
        if old['status'] not in {'pending', 'creating', 'editing'}:
            return old
        if old['status'] == 'editing' and action == 'allow':
            return old  # Edit revokes approval until a replacement preview exists.
        if old['status'] == 'creating' and action != 'allow':
            return old
        if old['status'] != 'creating' and old['expires_at'] <= now.isoformat():
            return {**old, 'status': 'expired'}
        return {**old, 'recovering': old['status'] == 'creating',
                'status': {'allow': 'creating', 'edit': 'editing', 'cancel': 'cancelled'}[action]}
    state = db.mutate_task_action_state(key(chat_id), claim)
    if not state or state.get('token') != token or state.get('message_id') != message_id:
        return 'This proposal is no longer active. Use /replan.'
    if state['status'] == 'editing':
        if state.get('task_reflow'):
            return '請輸入新的完整改排指令，或輸入 /cancel 保留原安排。'
        return 'Use a fresh study-plan correction to revise this proposal.' if state.get('study_revision') else 'Enter revised constraints, e.g. "move to tomorrow or later". Use /cancel to cancel or /replan to choose another window.'
    if state['status'] == 'cancelled':
        return 'Cancelled. Original calendar events kept.'
    if state['status'] == 'expired':
        return 'This proposal expired. Use /replan to review a fresh arrangement.'
    if state['status'] == 'done':
        return 'These calendar changes have already been applied.'
    if action != 'allow':
        return 'Changes are being reconciled. Use Allow to check their result.'
    lease = None
    if state.get('task_reflow'):
        lease = uuid4().hex
        writer = db.mutate_task_action_state('learning:tick', lambda old: {
            'claim': lease, 'until': (now + timedelta(minutes=10)).isoformat()}
            if not old or old['until'] <= now.isoformat() else old)
        if writer['claim'] != lease:
            return '另一項排程正在處理。稍候再按原卡的 Allow。'
    try:
        if lease:
            state = db.get_task_action_state(key(chat_id))
            if state.get('status') == 'done':
                return '這次改排已完成。'
        await planner.calendar.verify_owner()
        await apply(planner, {}, state, now)
        if state.get("focus_reservation"):
            from .planning_holds import save as save_hold
            save_hold(db,state["token"],[state["focus_reservation"]],now)
        if state.get('study_revision') or state.get('revision_additions'):
            from .study_revision import finish
            finish(planner, state)
    except ReflowReviewError:
        if not state.get('recovering'):
            db.mutate_task_action_state(key(chat_id), lambda old: {**old, 'status': 'pending'}
                                        if old.get('token') == token else old)
            return 'The arrangement changed before any writes. Use Edit for a fresh proposal, or Cancel. Nothing changed.'
        await reconcile(planner, state)
        return 'Recovery paused because an activity changed. Check Calendar before retrying Allow.'
    except CalendarError as error:
        try:
            await reconcile(planner, state)
        except CalendarError:
            if state.get('task_reflow'):
                return f"Calendar 變更暫停，尚未核對所有結果。{error} 請用原卡的 Allow 重試。"
            raise
        if state.get('task_reflow'):
            return f"Calendar 變更暫停。{error} 請用原卡的 Allow 繼續核對。"
        return 'Calendar changes paused. Some moves may already have succeeded. Tap Allow to recover; check Calendar if an activity changed externally.'
    else:
        db.mutate_task_action_state(key(chat_id), lambda old: {**old, 'status': 'done'} if old.get('token') == token else old)
    finally:
        if lease:
            db.mutate_task_action_state('learning:tick', lambda old:
                {**old, 'until': now.isoformat()} if old and old['claim'] == lease else old)
    if state.get('study_revision'):
        lines = ['Calendar updated.' if state['calendar_moves'] else 'Study plan reviewed.']
        lines += [f"{m['title']}: {m['start'][11:16]}–{m['end'][11:16]} · {m['minutes']} minutes" for m in state['calendar_moves']]
        lines += [f"Queued unfinished task: {m['title']} · {m['minutes']} minutes. Booking will be checked again." for m in state['revision_additions']]
        text='\n'.join(lines)
        if state.get('revision_breaks'):
            return {'messages':[{'text':text,'reply_markup':{'inline_keyboard':[[{'text':'解除本次休息保留','callback_data':'replan:release:'+token}]]}}]}
        return text
    if state.get('focus_reservation'):
        return {'messages':[{'text':'下午已保留給'+state['focus_reservation']['title']+'。已移開 '+str(len(state['calendar_moves']))+' 項讀書安排；固定活動保持原安排。用 /today 可查看目前結果。',
            'reply_markup':{'inline_keyboard':[[{'text':'解除這段保留','callback_data':'replan:release:'+token}]]}}]}
    if state.get('task_reflow'):
        label = f"{state['start'][:16]}–{state['end'][:16]}".replace('T', ' ')
        lines = [f"{label} 已移動 {len(state['calendar_moves'])} 項任務。"]
        lines += [f"{m['title']} → {m['start'][:16]}–{m['end'][11:16]}".replace('T', ' ', 1)
                  for m in state['calendar_moves']]
        lines += [f"{item['title']} → {item['start'][:16].replace('T', ' ')}（待原流程確認）"
                  for item in state.get('revision_additions', [])]
        lines += ['未能改排：' + line for line in state.get('unscheduled', [])]
        lines += ['保留行程：' + item['description'] for item in state.get('blocked_events', [])]
        return task_reflow_result(lines)
    return 'Calendar updated.\n' + '\n'.join(f"{m['title']}: {m['old_start'][:16]} → {m['start'][:16]}" for m in state['calendar_moves'])
