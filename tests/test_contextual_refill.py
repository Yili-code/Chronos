from datetime import datetime, timedelta

import pytest

from chronos import agenda_context, gap_refill, task_completion
from chronos.evening_agenda import send_today_agenda
from chronos.google_calendar import CalendarError
from chronos.study_reschedule import cancel_booking
from chronos.task_actions import task_fields
from test_learning_calendar import setup  # noqa: F401


def make_booking(planner, task, start, end, event_id='source'):
    state = {'status': 'scheduled', 'token': 'token-' + event_id, 'event_id': event_id,
             'snapshot': task_fields(task), 'start': start.isoformat(), 'end': end.isoformat(),
             'minutes': int((end - start).total_seconds() // 60)}
    planner.update(task['id'], lambda _: state)
    return state, {
        'id': event_id, 'etag': 'v1', 'summary': task['title'], '_calendar_id': planner.settings.calendar_id,
        'creator': {'email': planner.settings.calendar_account}, 'organizer': {'self': True},
        'start': {'dateTime': state['start']}, 'end': {'dateTime': state['end']},
        'extendedProperties': {'private': {'chronosTask': str(task['id']), 'chronosToken': state['token']}},
    }


@pytest.mark.asyncio
async def test_morning_agenda_persists_event_identity(setup):
    planner, task, calendar, telegram = setup
    now = datetime(2026, 10, 19, 8, tzinfo=planner.settings.tz)
    state, event = make_booking(planner, task, now + timedelta(hours=3), now + timedelta(hours=4))
    calendar.agenda.return_value = [event]
    telegram.send_message.return_value = {'ok': True, 'result': {'message_id': 121}}
    await send_today_agenda(planner.db, calendar, telegram, planner.settings, now)
    chat = planner.settings.telegram_chat_id
    stored = planner.db.get_task_action_state(f'agenda:message:{chat}:121')['entries'][0]
    assert (stored['task_id'], stored['event_id']) == (task['id'], state['event_id'])
    assert agenda_context.recent_entries(planner.db, chat, now) == [stored]
    resolved = agenda_context.operation(f'{task["title"]} 已提前完成', [task], [stored], now, None, None, None)
    assert (resolved.action, resolved.task_ids) == ('task_complete', [task['id']])


def test_reference_names_conversation_and_clock():
    now = datetime.fromisoformat('2026-12-06T11:00:00+08:00')
    tasks = [{'id': 1, 'title': '驗證創業構想'}, {'id': 2, 'title': '資料庫練習'}]
    entries = [{'title': t['title'], 'task_id': t['id'], 'start': {'dateTime': now.replace(hour=17+i).isoformat()}}
               for i, t in enumerate(tasks)]
    for message, recent in [('創業構想提前完成了', None), ('下午五點那個完成了', None),
                            ('下一個完成了', None), ('剛剛那個完成了', {'task_ids': [1]})]:
        got = agenda_context.operation(message, tasks, entries, now, None, recent, None)
        assert got.task_ids == [1]
    assert agenda_context.operation('驗證創業構想完成了，但還沒完成', tasks, entries, now, None, None, None) is None
    duplicate = {'id': 3, 'title': '驗證創業構想'}
    got = agenda_context.operation('驗證創業構想完成了', [*tasks, duplicate], entries, now, None, None, None)
    assert got.target_selection == 'ambiguous'


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['insert', 'locked', 'rest', 'no-fit', 'calendar-failure', 'keep-free', 'move', 'split'])
async def test_cancel_and_refill_once(setup, case):
    planner, source, calendar, _ = setup
    planner.settings.learning_auto_accept = True
    now = datetime(2026, 10, 17, 9, tzinfo=planner.settings.tz)
    begin = now.replace(hour=13)
    if case == 'rest':
        begin = begin.replace(hour=12)
    end = begin + timedelta(minutes=45)
    state, event = make_booking(planner, source, begin, end)
    candidate = planner.db.create_task('新任務', None, None, now, timing={'estimated_minutes': 90 if case in {'no-fit', 'split'} else 30, 'allow_split': case == 'split'})
    events = {'source': event}
    if case in {'locked', 'move'}:
        _, future = make_booking(planner, candidate, begin + timedelta(days=1),
                                 begin + timedelta(days=1, minutes=30), 'existing')
        if case == 'locked':
            future['locked'] = True
        events['existing'] = future

    async def get_event(key):
        return events.get(key)

    async def delete(key, etag):
        if case == 'calendar-failure':
            raise CalendarError('Unavailable')
        del events[key]

    async def insert(event):
        events[event['id']] = event
        return event

    async def move(key, patch, etag):
        events[key].update(patch)

    calendar.event.side_effect = get_event
    calendar.delete_event.side_effect = delete
    calendar.insert.side_effect = insert
    calendar.move_event.side_effect = move
    calendar.agenda.return_value = []
    calendar.busy.return_value = []
    if case == 'calendar-failure':
        with pytest.raises(CalendarError):
            await cancel_booking(planner, source, state, now)
        assert planner.get(source['id']) == state and 'source' in events
        calendar.insert.assert_not_awaited()
        return
    reply = await cancel_booking(planner, source, state, now, keep_gap=case == 'keep-free')
    assert planner.get(source['id'])['status'] == 'cancelled'
    assert 'source' not in events
    assert ('【新安排】' in reply) == (case in {'insert', 'move', 'split'})
    if case == 'move':
        assert set(events) == {'existing'}
        assert planner.get(candidate['id'])['start'] == begin.isoformat()
        calendar.move_event.assert_awaited_once()
    if case == 'split':
        assert planner.get(candidate['id'])['unplanned_minutes'] == 45
        calendar.insert.assert_awaited_once()
    if case not in {'insert', 'split'}:
        calendar.insert.assert_not_awaited()
    await cancel_booking(planner, source, state, now)
    calendar.delete_event.assert_awaited_once()


def test_released_interval_is_difference_only():
    start = datetime.fromisoformat('2026-12-06T11:00:00+08:00')
    half = timedelta(minutes=30)
    assert gap_refill.released((start, start + 2*half), (start, start + half)) == [(start + half, start + 2*half)]
    assert gap_refill.released((start, start + half), (start + half, start + 2*half)) == [(start, start + half)]


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['shorten', 'postpone', 'early-finish', 'external'])
async def test_release_updates_source_and_reuses_gap(setup, monkeypatch, mode):
    from chronos.study_reschedule import reschedule
    from chronos.task_calendar_visibility import booking

    planner, source, calendar, _ = setup
    planner.settings.learning_auto_accept = True
    now = datetime(2026, 10, 17, 9, tzinfo=planner.settings.tz)
    begin = now.replace(hour=8 if mode == 'early-finish' else 13)
    end = now.replace(hour=11) if mode == 'early-finish' else begin + timedelta(minutes=90)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(task_completion, 'datetime', FixedClock)
    state, event = make_booking(planner, source, begin, end)
    candidate = planner.db.create_task('第二項待辦', None, None, now, timing={'estimated_minutes': 30})
    events = {'source': event}

    async def get_event(key):
        return events.get(key)

    async def insert(body):
        events[body['id']] = body
        return body

    async def move(key, patch, etag):
        events[key].update(patch)

    calendar.event.side_effect = get_event
    calendar.insert.side_effect = insert
    calendar.move_event.side_effect = move
    calendar.agenda.return_value = []
    calendar.busy.return_value = []
    if mode == 'early-finish':
        task_completion.complete(planner, source)
        result = await task_completion.cancel_future(planner, source['id'], state['token'])
        assert planner.db.get_task(source['id'])['status'] == 'done'
        assert events['source']['end']['dateTime'] == now.isoformat()
        assert result == await task_completion.cancel_future(planner, source['id'], state['token'])
    elif mode == 'external':
        new_begin = begin + timedelta(days=1)
        new_end = end + timedelta(days=1)
        new_slot = {'start': new_begin.isoformat(), 'end': new_end.isoformat()}
        event.update({key: {'dateTime': value} for key, value in new_slot.items()})
        changes = {'source': {'booking': booking(state, str(source['id'])), 'slot': new_slot}}
        result = await gap_refill.reconcile_external(planner, changes, now)
        assert planner.get(source['id'])['start'] == new_slot['start']
        assert await gap_refill.reconcile_external(planner, changes, now) is None
        calendar.move_event.assert_not_awaited()
    else:
        command = '縮短為30分鐘' if mode == 'shorten' else f'{begin + timedelta(days=1):%Y-%m-%d %H:%M} 90'
        result = await reschedule(planner, source['id'], state['token'], command, now, update_id=432)
        assert planner.get(source['id'])['minutes'] == (30 if mode == 'shorten' else 90)
        assert planner.get(source['id'])['event_id'] == 'source'
    assert '【新安排】' in result
    assert planner.get(candidate['id'])['status'] == 'scheduled'
    assert len(events) == 2
    calendar.insert.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('status', ['scheduled', 'awaiting_feedback'])
async def test_morning_agenda_recognizes_completed_task_with_legacy_booking(setup, status):
    planner, task, calendar, telegram = setup
    now = datetime(2026, 10, 19, 8, tzinfo=planner.settings.tz)
    _, event = make_booking(planner, task, now + timedelta(hours=3), now + timedelta(hours=4))
    planner.update(task['id'], lambda state: {**state, 'status': status})
    planner.db.complete_task(task['id'], now - timedelta(days=1))
    calendar.agenda.return_value = [event]
    telegram.send_message.return_value = {'ok': True, 'result': {'message_id': 122}}
    await send_today_agenda(planner.db, calendar, telegram, planner.settings, now)
    assert '已完成' in telegram.send_message.await_args.args[1]
    entries = agenda_context.recent_entries(planner.db, planner.settings.telegram_chat_id, now)
    assert entries[0]['completed_task_id'] == task['id']
    assert entries[0]['task_id'] is None
    report = f'{task["title"]}已完成'
    assert '先前已標記完成' in agenda_context.completed_reply(planner.db, report, entries, [], now)
    assert agenda_context.completed_reply(planner.db, report, entries, [task], now) is None
    calendar.delete_event.assert_not_awaited()
