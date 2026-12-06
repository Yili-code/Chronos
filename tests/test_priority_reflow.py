from copy import deepcopy
from datetime import timedelta

import pytest

from chronos import booked_options, calendar_replan, task_slot
from chronos.google_calendar import CalendarError
from chronos.priority_reflow import named_request, requests_moves
from test_learning_calendar import NOW, setup
from test_task_slot import initialize


def conflict(planner, events, start, index, *, title=None, due=None):
    title = title or f'Flexible work {index}'
    task = planner.db.create_task(title, due, None, NOW, {})
    event_id, token = f'conflict-{index}', f'booking-{index}'
    end = start + timedelta(minutes=30)
    events[event_id] = {**deepcopy(events['target']), 'id': event_id, 'summary': title,
        'start': {'dateTime': start.isoformat()}, 'end': {'dateTime': end.isoformat()},
        'extendedProperties': {'private': {'chronosTask': str(task['id']), 'chronosToken': token}}}
    planner.update(task['id'], lambda old: {'status': 'scheduled', 'token': token,
        'event_id': event_id, 'start': start.isoformat(), 'end': end.isoformat(), 'minutes': 30})
    planner.db.mutate_task_action_state('learning:day:' + start.date().isoformat(),
                                       lambda old: {**(old or {}), token: 30})
    return task


def case(setup, count=1):
    planner, target, cal, events, _ = initialize(setup, booked=True, conflict=False)
    agenda = cal.agenda.side_effect
    cal.agenda.side_effect = lambda *args, **kwargs: agenda(*args)
    start = (NOW + timedelta(days=1)).replace(hour=9)
    others = [conflict(planner, events, start + timedelta(minutes=30*i), i) for i in range(count)]
    return planner, target, cal, events, start, others


async def preview(planner, task, start, **kwargs):
    result = await task_slot.preview(planner, 123, task, '', 42, NOW, start=start, priority=True, **kwargs)
    if isinstance(result, dict) and 'replan_token' in result['messages'][0]:
        calendar_replan.bind(planner.db, 123, 50, result['messages'][0])
    return result


async def respond(planner, action):
    state = planner.db.get_task_action_state(calendar_replan.key(123))
    return await calendar_replan.callback(planner, 123, 50, state['token'], action, NOW)


@pytest.mark.asyncio
@pytest.mark.parametrize('count', [0, 1, 2])
async def test_priority_updates_existing_events_and_tasks(setup, count):
    planner, target, calendar, events, start, others = case(setup, count)
    result = await preview(planner, target, start)
    message = result['messages'][0]
    assert message['reply_markup']['inline_keyboard'][0][0]['text'] == '確認重排'
    assert ('\n\n其他行程調整' in message['text']) == bool(count)
    calendar.move_event.assert_not_awaited()
    assert '已重排' in await respond(planner, 'allow')
    assert planner.get(target['id'])['start'] == start.isoformat()
    for task in others:
        saved = planner.get(task['id'])
        assert saved['start'] >= planner.get(target['id'])['end']
        assert saved['minutes'] == 30
        assert saved['start'] == events[saved['event_id']]['start']['dateTime']
    assert calendar.move_event.await_count == count + 1
    calendar.insert.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['meeting', 'deadline', 'lock'])
async def test_priority_reports_blocking_task_without_writes(setup, reason):
    planner, target, calendar, events, start, _ = case(setup, count=0)
    title = 'SFP meeting' if reason == 'meeting' else 'Blocking work'
    task = conflict(planner, events, start, 0, title=title,
                    due=(start + timedelta(minutes=30)) if reason == 'deadline' else None)
    if reason == 'lock':
        planner.update(task['id'], lambda old: {**old, 'pinned': True})
    result = await preview(planner, target, start)
    assert title in result
    calendar.move_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_priority_cancel_leaves_originals(setup):
    planner, target, calendar, events, start, _ = case(setup)
    before = deepcopy(events)
    await preview(planner, target, start)
    assert '原安排已保留' in await respond(planner, 'cancel')
    assert '原安排已保留' in await respond(planner, 'allow')
    assert events == before
    calendar.move_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_natural_edit_uses_existing_task_and_no_model(setup):
    planner, target, calendar, events, start, _ = case(setup)
    text = f"把 {target['title']} 移到明天九點，原本的行程另外安排"
    assert requests_moves(text)
    assert not requests_moves(text + '，可以嗎？')
    result = await named_request(planner, 123, text, 42, NOW)
    assert '已重排' in result
    assert planner.get(target['id'])['start'] == start.isoformat()
    planner.ai.parse_schedule_edit.assert_not_awaited()


@pytest.mark.asyncio
async def test_reverses_calendar_and_tasks_after_second_write_fails(setup):
    planner, target, calendar, events, start, others = case(setup, 2)
    before = {task['id']: deepcopy(planner.get(task['id'])) for task in [target, *others]}
    move = calendar.move_event.side_effect
    async def fail_second(event_id, body, etag):
        if event_id == 'conflict-1':
            raise CalendarError('Second move failed.')
        return await move(event_id, body, etag)
    calendar.move_event.side_effect = fail_second
    await preview(planner, target, start)
    result = await respond(planner, 'allow')
    assert '所有行程都在原時段' in result
    assert all(planner.get(task_id) == original for task_id, original in before.items())
    assert all(events[original['event_id']]['start']['dateTime'] == original['start']
               for original in before.values())


@pytest.mark.asyncio
async def test_booked_conflict_card_preserves_alternatives_and_formats_sections(setup):
    planner, target, calendar, events, start, _ = case(setup)
    state = planner.get(target['id'])
    result = await planner.revise(target['id'], state['token'], f"{start:%Y-%m-%d %H:%M}", NOW)
    message = result['messages'][0]
    for section in ('近期行程', '相關日期的行事曆空檔', '最早可用空檔'):
        assert '\n\n' + section in message['text']
    for index, row in enumerate(message['reply_markup']['inline_keyboard'][:-1]):
        assert f'pick{index}' in row[0]['callback_data']
    assert [button['text'] for button in message['reply_markup']['inline_keyboard'][-1]] == ['重排衝突行程', '保留原安排']
    planner.db.mutate_task_action_state('learning:edit-chat:123', lambda old: {
        **message['learning_edit'], 'prompt_message_id': 9,
        'expires_at': (NOW + timedelta(hours=2)).isoformat()})
    result = await booked_options.select_slot(planner, 123, 9, target['id'], state['token'], 'reflow', 2, now=NOW)
    assert result['messages'][0]['reply_markup']['inline_keyboard'][0][0]['text'] == '確認重排'
    calendar.move_event.assert_not_awaited()



@pytest.mark.asyncio
async def test_named_range_uses_priority_and_preserves_duration(setup):
    planner, target, calendar, events, start, _ = case(setup, count=2)
    result = await named_request(planner, 123,
        f"把明天早上九點到十二點的行程重新安排，這段時間留給 {target['title']}", 42, NOW)
    assert '已重排' in result['messages'][0]['text']
    assert planner.get(target['id'])['start'] == start.isoformat()
    assert planner.get(target['id'])['minutes'] == 60
    from chronos.planning_holds import windows
    assert windows(planner.db) == [(start + timedelta(hours=1), start + timedelta(hours=3))]
    planner.ai.parse_schedule_edit.assert_not_awaited()


@pytest.mark.asyncio
async def test_late_exception_requires_separate_confirmation(setup):
    planner, target, calendar, events, start, _ = case(setup, count=0)
    start = start.replace(hour=21)
    result = await preview(planner, target, start, execute=True)
    message = result['messages'][0]
    assert message['reply_markup']['inline_keyboard'][-1][0]['text'] == '本次放寬工作時段'
    calendar.move_event.assert_not_awaited()
    planner.db.mutate_task_action_state('learning:edit-chat:123', lambda old: {
        **message['learning_edit'], 'prompt_message_id': 9,
        'expires_at': (NOW + timedelta(hours=2)).isoformat()})
    result = await booked_options.select_slot(planner, 123, 9, target['id'], planner.get(target['id'])['token'],
                                             'reflowhours', 43, now=NOW)
    assert '本次僅放寬目標行程的工作時段' in result['messages'][0]['text']
    calendar_replan.bind(planner.db, 123, 50, result['messages'][0])
    calendar.move_event.assert_not_awaited()
    assert '已重排' in await respond(planner, 'allow')
    assert planner.get(target['id'])['start'] == start.isoformat()
