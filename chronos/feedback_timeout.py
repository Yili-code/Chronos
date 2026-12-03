"""Durable timeout of a successfully delivered work-session check-in."""
from datetime import datetime, timedelta
import logging
from uuid import uuid4

from .calendar_ownership import owned_single_event
from .google_calendar import CalendarError
from .study_reflow import bounds
from .task_actions import task_fields
from .task_timing import task_sort_key

NOTICES = 'learning:timeout-outbox'
MOVES = 'learning:timeout-moves'
logger = logging.getLogger(__name__)


def notice_key(token):
    return 'learning:timeout-notice:' + token


def eligible(task, state, now):
    return (state.get('status') == 'awaiting_feedback' and state.get('delivery') == 'feedback_sent'
            and state.get('feedback_sent_at') and state.get('message_id') is not None
            and not state.get('timeout_replanned') and not state.get('reset_remaining_sessions')
            and not state.get('split_operation') and not state.get('locked') and not state.get('pinned')
            and state.get('snapshot') == task_fields(task)
            and now >= datetime.fromisoformat(state['feedback_sent_at']) + timedelta(hours=1)
            and now.isoformat() >= state.get('feedback_interaction_until', ''))


def hold_reply(planner, task_id, message_id, now):
    ref = planner.db.get_task_action_state(f'learning:feedback-message:{message_id}')
    if not ref or ref.get('task_id') != task_id:
        return None
    state = planner.update(task_id, lambda old:
        {**old, 'feedback_interaction_until': (now + timedelta(minutes=15)).isoformat()}
        if old and old.get('status') == 'awaiting_feedback' and old.get('message_id') == message_id
        and old.get('token') == ref['token'] and not old.get('timeout_move') else old)
    return bool(state and state.get('status') == 'awaiting_feedback' and state.get('message_id') == message_id
                and state.get('token') == ref['token'] and not state.get('timeout_move'))


def manually_eligible(task, state, now):
    status = state.get('status')
    end = state.get('end')
    return (status in {'scheduled', 'awaiting_feedback', 'needs_replan'}
            and (status != 'needs_replan' or state.get('delivery') == 'timeout_result')
            and bool(state.get('event_id') and end)
            and datetime.fromisoformat(end) <= now
            and not any(state.get(key) for key in (
                'feedback', 'partial_draft', 'pending_reschedule', 'timeout_move',
                'reset_remaining_sessions', 'split_operation', 'locked', 'pinned'))
            and state.get('feedback_interaction_until', '') <= now.isoformat()
            and task_fields(task) == state.get('snapshot'))


async def replan_unreported(planner, now, *, update_id=None):
    db = planner.db
    claim = uuid4().hex
    lease = db.mutate_task_action_state('learning:tick', lambda old:
        {'claim': claim, 'until': (now + timedelta(minutes=10)).isoformat()}
        if not old or old['until'] <= now.isoformat() else old)
    if lease['claim'] != claim:
        return '排程正在處理，請稍後再試 /replan_unreported。'
    try:
        from .study_reset import ACTIVE, KEY
        if (db.get_task_action_state(KEY) or {}).get('status') in ACTIVE:
            return '行事曆重建尚在處理，完成後可再執行 /replan_unreported。'
        candidates = [(task, state) for task in db.list_open_tasks()
                      if manually_eligible(task, state := planner.get(task['id']) or {}, now)
                      and (update_id is None or state.get('unreported_update_id') != update_id)]
        if not candidates:
            return '沒有符合條件的任務。'
        candidates.sort(key=lambda pair: task_sort_key(pair[0], planner.settings.tz))
        counts = {'moved': 0, 'unplaced': 0, 'changed': 0, 'checking': 0}
        for task, state in candidates:
            try:
                result = await process(planner, task, state, now, manual=True, update_id=update_id)
            except CalendarError:
                result = 'checking' if (planner.get(task['id']) or {}).get('timeout_move') else 'changed'
            counts[result or 'changed'] += 1
        return (f"共 {len(candidates)} 項已過時段且未回報的任務。"
                f"已重排 {counts['moved']} 項，無法重排 {counts['unplaced']} 項，"
                f"行程有變更或無法核對 {counts['changed']} 項，等待同步核對 {counts['checking']} 項。"
                "\n個別結果會透過 Telegram 通知，也可用 /plan 查看。")
    finally:
        db.mutate_task_action_state('learning:tick', lambda old:
            {**old, 'until': now.isoformat()} if old and old.get('claim') == claim else old)


async def process(planner, task, state, now, *, manual=False, update_id=None):
    from .backward_planning import reserved_windows
    from .learning_calendar import find_slot
    from .replan_time import booking_locked
    from .study_reschedule import scheduling_inputs

    db, cfg = planner.db, planner.settings
    if not state.get('timeout_move'):
        check = manually_eligible if manual else eligible
        if not check(task, state, now):
            return
        await planner.calendar.verify_owner()
        event = await planner.calendar.event(state['event_id'])
        props = (event or {}).get('extendedProperties', {}).get('private', {})
        if (not event or not owned_single_event(event, cfg) or booking_locked(event, state)
                or props.get('chronosTask') != str(task['id']) or props.get('chronosToken') != state['token']
                or bounds(event, cfg.tz) != tuple(datetime.fromisoformat(state[k]) for k in ('start', 'end'))):
            return
        horizon = now + timedelta(days=7)
        events = await planner.calendar.agenda(now, horizon)
        busy, reservations, budgets, policy = scheduling_inputs(planner, task['id'], state, events, now, 8)
        slot = find_slot(task, now, [*busy, *reserved_windows(db)], reservations, cfg, state['minutes'],
                         budgets, policy, window=(now, horizon))
        operation = {'id': uuid4().hex, 'etag': event['etag'], 'manual': manual,
                     'slot': [value.isoformat() for value in slot] if slot else None,
                     'update_id': update_id}
        def claim():
            current = planner.get(task['id'])
            live = db.get_task(task['id'])
            index = db.get_task_action_state(MOVES) or {}
            if current != state or not live or live['status'] != 'open' or not check(live, current, now):
                return False
            db._save_task_action_state(MOVES, {**index, str(task['id']): operation['id']})
            db._save_task_action_state(f"learning:task:{task['id']}", {**state, 'timeout_move': operation})
            return True
        if not db._run_task_action(claim):
            return
        state = {**state, 'timeout_move': operation}
    operation = state['timeout_move']
    slot = operation['slot']
    failure = None
    if slot:
        await planner.calendar.verify_owner()
        event = await planner.calendar.event(state['event_id'])
        props = (event or {}).get('extendedProperties', {}).get('private', {})
        verified = (event and owned_single_event(event, cfg)
                    and props.get('chronosTask') == str(task['id']) and props.get('chronosToken') == state['token'])
        target = tuple(datetime.fromisoformat(value) for value in slot)
        already_moved = verified and props.get('chronosTimeout') == operation['id']
        if already_moved and bounds(event, cfg.tz) != target:
            failure = '自動改期後行事曆又有變更。請用 /plan 查看。'
        elif not already_moved:
            live = db.get_task(task['id'])
            if (not verified or event['etag'] != operation['etag'] or booking_locked(event, state)
                    or not live or live['status'] != 'open' or task_fields(live) != state['snapshot']):
                failure = '任務或原行程有變更。請用 /plan 查看。'
            else:
                events = await planner.calendar.agenda(*target)
                busy, reservations, budget, policy = scheduling_inputs(planner, task['id'], state, events, target[0], 1)
                if find_slot(live, now, [*busy, *reserved_windows(db)], reservations, cfg, state['minutes'],
                             budget, policy, window=target, align_minutes=False) != target:
                    failure = '候選空檔已失效。可用 /plan 選擇其他時段。'
                else:
                    await planner.calendar.move_event(state['event_id'], {
                        'start': {'dateTime': slot[0], 'timeZone': cfg.timezone},
                        'end': {'dateTime': slot[1], 'timeZone': cfg.timezone},
                        'extendedProperties': {**event.get('extendedProperties', {}),
                                               'private': {**props, 'chronosTimeout': operation['id']}}
                    }, operation['etag'])
                    moved = await planner.calendar.event(state['event_id'])
                    if (not moved or moved.get('extendedProperties', {}).get('private', {}).get('chronosTimeout')
                            != operation['id'] or bounds(moved, cfg.tz) != target):
                        raise CalendarError('Automatic booking move needs reconciliation.')
                    event = moved
        if not failure:
            live = db.get_task(task['id'])
            if not live or live['status'] != 'open':
                props = event.get('extendedProperties', {})
                restored = {k: v for k, v in props.get('private', {}).items() if k != 'chronosTimeout'}
                await planner.calendar.move_event(state['event_id'], {
                    'start': {'dateTime': state['start'], 'timeZone': cfg.timezone},
                    'end': {'dateTime': state['end'], 'timeZone': cfg.timezone},
                    'extendedProperties': {**props, 'private': restored}
                }, event['etag'])
                failure = '任務已結束，原行程保留。'
    else:
        failure = '截止前找不到符合時長、行程與工時限制的空檔。可用 /plan 調整。'

    feedback_ids = []
    course_session = None
    if not failure and not operation.get('manual'):
        if state.get('delivery') == 'feedback_sent' and state.get('message_id'):
            feedback_ids.append(state['message_id'])
        course_session = db.get_course_session_by_survey_task(task['id'])
        if course_session and course_session.reply_message_id is None:
            feedback_ids.append(course_session.prompt_message_id)
        else:
            course_session = None
    retire_at = datetime.now(cfg.tz).timestamp() + 3 if feedback_ids else None

    def finish():
        current = planner.get(task['id'])
        live = db.get_task(task['id'])
        if not current or current.get('timeout_move') != operation:
            return
        index = db.get_task_action_state(NOTICES) or {}
        moves = db.get_task_action_state(MOVES) or {}
        days = {v[:10] for v in [state['start'], *(slot or [])[:1]]}
        buckets = {day: db.get_task_action_state('learning:day:' + day) or {} for day in days}
        updated = {k: v for k, v in current.items()
                   if k not in {'timeout_move', 'feedback_sent_at', 'feedback_interaction_until',
                                'partial_draft', 'superseded_schedule_id', 'nightly_slot'}}
        updated['timeout_replanned'] = current.get('timeout_replanned', False) or not operation.get('manual')
        updated['delivery'] = 'timeout_result'
        if operation.get('manual') and operation.get('update_id') is not None:
            updated['unreported_update_id'] = operation['update_id']
        if not failure:
            updated.update(start=slot[0], end=slot[1], status='scheduled', message_id=None)
            buckets[state['start'][:10]].pop(state['token'], None)
            buckets[slot[0][:10]][state['token']] = state['minutes']
            for day, bucket in buckets.items():
                db._save_task_action_state('learning:day:' + day, bucket)
        else:
            updated['status'] = 'needs_replan'
        if not live or live['status'] != 'open':
            updated['status'] = 'finished'
        notice = {'status': 'pending', 'task_id': task['id'], 'title': task['title'][:160],
                  'old': [state['start'], state['end']], 'new': slot if not failure else None,
                  'failure': failure, 'source': 'manual_unreported' if operation.get('manual') else 'no_feedback_timeout',
                  'chat_id': cfg.telegram_chat_id,
                  'retire_feedback_ids': list(dict.fromkeys(feedback_ids)),
                  'retire_feedback_at': retire_at}
        moves.pop(str(task['id']), None)
        db._save_task_action_state(MOVES, moves)
        if live and live['status'] == 'open':
            if course_session:
                db._save_task_action_state('course-progress-retired:' + course_session.session_id, {'retired': True})
            db._save_task_action_state(notice_key(operation['id']), notice)
            db._save_task_action_state(NOTICES, {**index, operation['id']: True})
        db._save_task_action_state(f"learning:task:{task['id']}", updated)
        if live and live['status'] == 'open':
            return "unplaced" if failure else "moved"

    outcome = db._run_task_action(finish)
    if outcome == 'moved':
        for feedback_id in dict.fromkeys(feedback_ids):
            await planner.telegram.track_delivery({'ok': True, 'result': {'message_id': feedback_id}},
                                                  cfg.telegram_chat_id, requires_reply=False, deadline=retire_at)
    return outcome


async def recover(planner, now):
    db = planner.db
    for task_id, marker in (db.get_task_action_state(MOVES) or {}).items():
        task_id = int(task_id)
        state = planner.get(task_id) or {}
        if (state.get('timeout_move') or {}).get('id') != marker:
            db.mutate_task_action_state(MOVES, lambda old:
                {k: v for k, v in (old or {}).items() if k != str(task_id) or v != marker})
            continue
        task = db.get_task(task_id) or {'id': task_id, **state['snapshot']}
        await tick_task(planner, task, state, now)


async def tick_task(planner, task, state, now):
    try:
        await process(planner, task, state, now)
    except CalendarError:
        logger.warning("Automatic replan requires retry or reconciliation")


async def deliver(planner, now=None):
    db = planner.db
    now = now or datetime.now(planner.settings.tz)
    for token in db.get_task_action_state(NOTICES) or {}:
        key = notice_key(token)
        claim = uuid4().hex
        notice = db.mutate_task_action_state(key, lambda old:
            {**old, 'status': 'sending', 'claim': claim, 'attempts': old.get('attempts', 0) + 1,
             'claimed_at': now.isoformat()}
            if old and old.get('status') == 'pending' and old.get('retry_after', '') <= now.isoformat() else old)
        if not notice or notice.get('claim') != claim:
            if (notice and notice.get('status') == 'sending'
                    and now >= datetime.fromisoformat(notice['claimed_at']) + timedelta(minutes=2)):
                def close_uncertain():
                    current = db.get_task_action_state(key)
                    index = db.get_task_action_state(NOTICES) or {}
                    if current != notice:
                        return
                    db._save_task_action_state(key, {**current, 'status': 'uncertain'})
                    index.pop(token, None)
                    db._save_task_action_state(NOTICES, index)
                db._run_task_action(close_uncertain)
            continue

        for feedback_id in notice.get('retire_feedback_ids', []):
            await planner.telegram.track_delivery(
                {'ok': True, 'result': {'message_id': feedback_id}},
                notice['chat_id'], requires_reply=False, deadline=notice['retire_feedback_at'])

        def label(pair):
            a, b = (datetime.fromisoformat(value).astimezone(planner.settings.tz) for value in pair)
            return f'{a:%m/%d %H:%M}–{b:%m/%d %H:%M}' if a.date() != b.date() else f'{a:%m/%d %H:%M}–{b:%H:%M}'

        outcome = ('任務已自動重新安排' if notice['new'] else '任務未能自動重新安排')
        reason = '已過安排時間且未回報進度' if notice.get('source') == 'manual_unreported' else '超過 60 分鐘未回報進度'
        if notice.get('source') == 'manual_unreported':
            outcome = '任務已重新安排' if notice['new'] else '任務未能重新安排'
        text = '\n'.join([outcome, notice['title'], '原因：' + reason,
                         '原安排：' + label(notice['old']),
                         '新安排：' + label(notice['new']) if notice['new'] else notice['failure']])
        try:
            result = await planner.telegram.send_message(notice['chat_id'], text, requires_response=True,
                reply_markup={'inline_keyboard': [[{'text': '已讀', 'callback_data': 'timeout-read:' + token}]]})
        except Exception:
            result = None
        message_id = (result or {}).get('result', {}).get('message_id')
        status = ('unread' if isinstance(message_id, int) else
                  'pending' if result is not None and not result.get('ok') and notice['attempts'] < 3 else
                  'failed' if result is not None and not result.get('ok') else 'uncertain')

        def record():
            current = db.get_task_action_state(key)
            index = db.get_task_action_state(NOTICES) or {}
            if current.get('claim') != claim or current.get('status') not in {'sending', 'uncertain'}:
                return
            db._save_task_action_state(key, {**current, 'status': status, 'message_id': message_id,
                'retry_after': (now + timedelta(minutes=5 * notice['attempts'])).isoformat()})
            if status != 'pending':
                index.pop(token, None)
                db._save_task_action_state(NOTICES, index)
        db._run_task_action(record)


async def acknowledge(db, telegram, token, chat_id, message_id, now):
    key = notice_key(token)
    claim = uuid4().hex
    state = db.mutate_task_action_state(key, lambda old:
        {**old, 'status': 'read', 'message_id': message_id, 'read_at': now.isoformat(), 'delete_claim': claim}
        if old and old.get('chat_id') == chat_id
        and ((old.get('status') == 'unread' and old.get('message_id') == message_id)
             or old.get('status') in {'sending', 'uncertain'}) else old)
    if not state or state.get('delete_claim') != claim:
        return
    db.mutate_task_action_state(NOTICES, lambda old: {k: v for k, v in (old or {}).items() if k != token})
    try:
        result = await telegram.request('deleteMessage', {'chat_id': chat_id, 'message_id': message_id})
        if not result.get('ok') and 'not found' not in result.get('description', '').casefold():
            await telegram.request('editMessageReplyMarkup', {
                'chat_id': chat_id, 'message_id': message_id, 'reply_markup': {'inline_keyboard': []}})
    except RuntimeError:
        pass
