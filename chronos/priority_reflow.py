"""Owner-authorized priority moves and recovery for existing Calendar bookings."""
from datetime import datetime, time, timedelta
import re
from uuid import uuid4

from .google_calendar import CalendarError
from .study_reflow import apply, bounds, record_move, ReflowReviewError


MOVE_OTHERS = re.compile(
    r"(?:其他|原本(?:的)?|原有(?:的)?|衝突(?:的)?|這段時間(?:的)?)(?:[^，。！？\n]{0,12})"
    r"(?:移走|移開|往後排|往後移|另外安排|另排|重新安排|重排|改排)"
    r"|(?:重排|另外安排|移開|移走)(?:[^，。！？\n]{0,8})(?:其他|衝突|原本的)(?:行程|安排)"
    r"|(?:行程|安排)(?:重新安排|重排)[，,。 ]+(?:這段時間)?留給",
)


def permits_moves(text):
    return not re.search(
        r"不要|不用|不必|不能|不想|可以嗎|能不能|能否|是否|如果|假設|例如|有人|[?？]", text)


def requests_moves(text):
    from .task_references import operation_text
    return permits_moves(text) and bool(MOVE_OTHERS.search(operation_text(text)))


def bound_request(text):
    return requests_moves(text) and not re.search(
        r"(?:今天|明天|後天|星期|週[一二三四五六日天]|\d{1,2}[:/]\d{1,2}|[一二三四五六七八九十\d]+點)",
        text)


def outside_hours(cfg, start, end):
    midnight = datetime.combine(start.date(), time(), cfg.tz)
    return (start < midnight + timedelta(hours=cfg.learning_start_hour)
            or end > midnight + timedelta(hours=cfg.learning_end_hour))


def target_window(cfg, period, minutes):
    begin, stop = (value.astimezone(cfg.tz) for value in period)
    start = max(begin, datetime.combine(begin.date(), time(cfg.learning_start_hour), cfg.tz))
    end = start + timedelta(minutes=minutes)
    return (start, end) if end <= stop else None


async def named_request(planner, chat_id, text, update_id, now, *, bound_task_id=None):
    from .task_slot import preview
    from .replan_time import edit_time, window
    matches = [task for task in planner.db.list_open_tasks()
               if task['title'].casefold() in text.casefold()]
    if len(matches) != 1:
        return '請指定一項既有任務與要保留的日期、時間，或回覆原本的空檔清單。'
    task = matches[0]
    if bound_task_id is not None and task['id'] != bound_task_id:
        return '這則回覆綁定的是另一項任務。請從目標任務或一般對話重新提出。'
    state = planner.get(task['id']) or {}
    if state.get('status') != 'scheduled':
        return '請先為這項任務建立時段，再優先改排既有行程。'
    # Reuse the deterministic date parsing for a named task when a clause contains just its time.
    clauses = [part.strip() for part in re.split(r"[，,。]", text)]
    for clause in clauses:
        if task['title'].casefold() in clause.casefold():
            match = re.search(r"(?:移到|改到|排到|安排在|排在)\s*(.+)$", clause)
            if match:
                start = edit_time(match[1], now, datetime.fromisoformat(state['start']))
                if start:
                    return await preview(planner, chat_id, task, text, update_id, now,
                                         start=start, priority=True, execute=True)
        match = re.search(r"((?:明天|今天|後天).+?)的?(?:行程|安排)", clause)
        if match and (period := window(match[1].removesuffix('的'), now)):
            return await preview(planner, chat_id, task, text, update_id, now,
                                 period=period, priority=True, execute=True, reserve_period=True)
    return await preview(planner, chat_id, task, text, update_id, now,
                         priority=True, execute=True)


async def verify(planner, review):
    cfg = planner.settings
    moves = review['calendar_moves']
    start = min(datetime.fromisoformat(value) for value in [review['start'], *(m['start'] for m in moves)])
    end = max(datetime.fromisoformat(value) for value in [review['end'], *(m['end'] for m in moves)])
    events = await planner.calendar.agenda(start, end, deduplicate=False)
    events = [e for e in events if e.get('status') != 'cancelled']
    from .learning_calendar import overlaps
    for hold in review.get('priority_holds', []):
        reserve = tuple(datetime.fromisoformat(hold[k]) for k in ('start', 'end'))
        if any(overlaps(*reserve, [bounds(e, cfg.tz)]) for e in events if e.get('transparency') != 'transparent'):
            raise CalendarError('保留時段出現新的 Calendar 衝突。')
    for move in moves:
        expected = tuple(datetime.fromisoformat(move[k]) for k in ('start', 'end'))
        matching = [e for e in events if e.get('extendedProperties', {}).get('private', {}).get(
            'chronosToken') == move['task_token']]
        saved = planner.get(move['task_id']) or {}
        if (len(matching) != 1 or matching[0]['id'] != move['event_id']
                or bounds(matching[0], cfg.tz) != expected
                or any(overlaps(*expected, [bounds(e, cfg.tz)]) for e in events
                       if e is not matching[0] and e.get('transparency') != 'transparent')
                or any(saved.get(k) != move[k] for k in ('start', 'end', 'minutes'))):
            raise CalendarError(f"「{move['title']}」的 Calendar 時段、重疊或任務同步未通過核對。")


async def restore(planner, review):
    """Restore only writes made by this review, with fresh ETags."""
    restored, unresolved = [], []
    for move in reversed(review['calendar_moves']):
        try:
            saved = planner.get(move['task_id']) or {}
            original = review['priority_states'][str(move['task_id'])]
            event = await planner.calendar.event(move['event_id'])
            props = (event or {}).get('extendedProperties', {}).get('private', {})
            old = tuple(datetime.fromisoformat(move[k]) for k in ('old_start', 'old_end'))
            new = tuple(datetime.fromisoformat(move[k]) for k in ('start', 'end'))
            if (not event or event.get('status') == 'cancelled'
                    or props.get('chronosTask') != str(move['task_id'])
                    or props.get('chronosToken') != move['task_token']
                    or saved.get('token') != move['task_token']):
                raise CalendarError('Booking identity changed.')
            live = bounds(event, planner.settings.tz)
            rollback_marker = 'rollback-' + review['token']
            if live == new and live != old and props.get('chronosReflow') == review['token']:
                await planner.calendar.move_event(move['event_id'], {
                    'start': {'dateTime': move['old_start'], 'timeZone': planner.settings.timezone},
                    'end': {'dateTime': move['old_end'], 'timeZone': planner.settings.timezone},
                    'extendedProperties': {**event.get('extendedProperties', {}), 'private': {
                        **props, 'chronosReflow': rollback_marker}},
                }, event['etag'])
                event = await planner.calendar.event(move['event_id'])
                if (not event or bounds(event, planner.settings.tz) != old
                        or event.get('extendedProperties', {}).get('private', {}).get(
                            'chronosReflow') != rollback_marker):
                    raise CalendarError('Restoration could not be verified.')
            elif live != old:
                raise CalendarError('Calendar changed outside this review.')
            if saved != original:
                if (saved.get('status') != 'scheduled' or saved.get('event_id') != move['event_id']
                        or saved.get('start') != move['start'] or saved.get('end') != move['end']):
                    raise CalendarError('Task changed outside this review.')
                record_move(planner, {**move, 'old_start': move['start'],
                    'start': move['old_start'], 'end': move['old_end'], 'minutes': original['minutes']})
                planner.update(move['task_id'], lambda current: original if
                               current.get('token') == original['token']
                               and current.get('start') == original['start']
                               and current.get('end') == original['end'] else current)
                if planner.get(move['task_id']) != original:
                    raise CalendarError('Restored task could not be verified.')
            restored.append(move['title'])
        except CalendarError:
            unresolved.append(move['title'])
    return restored, unresolved


async def finish(planner, review, now, *, writer_held=False):
    from .calendar_replan import key
    from .task_slot import card
    db = planner.db
    lease, review_key = review['lease'], key(review['chat_id'])

    def status(value, **details):
        return db.mutate_task_action_state(review_key, lambda old: {
            **old, 'status': value, 'lease_until': now.isoformat(), **details
        } if old and old.get('lease') == lease else old)

    writer = None
    if not writer_held:
        claim = uuid4().hex
        lock = db.mutate_task_action_state('learning:tick', lambda old: {
            'claim': claim, 'until': (now + timedelta(minutes=10)).isoformat()
        } if not old or old['until'] <= now.isoformat() else old)
        if lock['claim'] != claim:
            stored = status('partial' if review.get('priority_started') else 'pending')
            result = card(stored)
            result['messages'][0]['text'] += '\n\n另一項排程正在更新，請稍後重試。'
            return result
        writer = claim
    try:
        try:
            await planner.calendar.verify_owner()
        except CalendarError:
            stored = status('partial' if review.get('priority_started') else 'pending')
            result = card(stored)
            result['messages'][0]['text'] += '\n\n目前無法連線核對 Calendar，請稍後重試。'
            return result
        if not review.get('priority_started'):
            status('creating', priority_started=True, lease_until=(now + timedelta(minutes=3)).isoformat())
            try:
                await apply(planner, {}, review, now)
                await verify(planner, review)
            except ReflowReviewError as error:
                status('rolled_back')
                return f'無法重排，本次尚未寫入 Calendar。{error}'
            except CalendarError as error:
                failure = '重排未完成。' + str(error)
            else:
                holds = review.get('priority_holds', [])
                if holds:
                    from .planning_holds import save
                    save(db, review['token'], holds, now)
                status('done')
                target = review['slot_target']
                from .schedule_dialogue import label
                slot = tuple(datetime.fromisoformat(target[k]) for k in ('start', 'end'))
                reply = f"已重排「{target['title']}」至 {label(slot)}，並核對 {len(review['calendar_moves']) - 1} 項衝突行程。"
                if holds:
                    return {'messages': [{'text': reply + ' 指定範圍的其餘時間已保留。',
                        'reply_markup': {'inline_keyboard': [[{'text': '解除這段保留',
                            'callback_data': f"replan:release:{review['token']}"}]]}}]}
                return reply
        else:
            failure = '上次重排未完成。'
        if review.get('priority_holds'):
            from .planning_holds import release
            release(db, review['chat_id'], review['token'])
        restored, unresolved = await restore(planner, review)
        if not unresolved:
            status('rolled_back')
            return failure + '\n已核對：所有行程都在原時段。'
        stored = status('partial', priority_started=True)
        result = card(stored)
        result['messages'][0]['text'] = (failure + '\n\n原時段已核對：' + ('、'.join(restored) or '無')
            + '\n尚未恢復：' + '、'.join(unresolved) + '\n請查看 Calendar，或按「繼續核對」。')
        return result
    finally:
        if writer:
            db.mutate_task_action_state('learning:tick', lambda old: {**old, 'until': now.isoformat()}
                                       if old and old.get('claim') == writer else old)
