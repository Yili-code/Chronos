from copy import deepcopy
from datetime import timedelta

import pytest

from chronos import feedback_timeout
from chronos.google_calendar import CalendarError
from chronos.task_actions import task_fields
from test_learning_calendar import NOW, setup
from test_system import system


def booking(setup):
    planner, task, calendar, bot = setup
    start = NOW - timedelta(hours=3)
    end = start + timedelta(minutes=30)
    state = {
        'status': 'awaiting_feedback', 'delivery': 'feedback_sent', 'proactive_feedback': True,
        'feedback_sent_at': (NOW - timedelta(hours=1)).isoformat(), 'snapshot': task_fields(task),
        'start': start.isoformat(), 'end': end.isoformat(), 'token': 'checkin', 'minutes': 30,
        'message_id': 50, 'event_id': 'same-event',
    }
    planner.update(task['id'], lambda _: state)
    event = {'id': state['event_id'], 'etag': 'original',
             'creator': {'email': planner.settings.calendar_account}, 'organizer': {'self': True},
             'start': {'dateTime': state['start']}, 'end': {'dateTime': state['end']},
             'extendedProperties': {'private': {'chronosTask': str(task['id']), 'chronosToken': state['token']}}}
    calendar.event.side_effect = lambda _: deepcopy(event)
    calendar.agenda.return_value = []
    bot.send_message.return_value = {'ok': True, 'result': {'message_id': 51}}
    return planner, task, calendar, bot, state, event


@pytest.mark.asyncio
@pytest.mark.parametrize('lost_response', [False, True])
async def test_timeout_reuses_task_and_event_with_durable_notice(setup, lost_response):
    planner, task, calendar, bot, state, event = booking(setup)

    async def move(event_id, body, etag):
        assert event_id == state['event_id'] and etag == 'original'
        event.update(body, etag='moved')
        if lost_response:
            raise CalendarError('Response lost')
    calendar.move_event.side_effect = move
    await feedback_timeout.process(planner, task, state, NOW - timedelta(seconds=1))
    calendar.move_event.assert_not_awaited()
    if lost_response:
        with pytest.raises(CalendarError):
            await feedback_timeout.process(planner, task, state, NOW)
        await feedback_timeout.recover(planner, NOW + timedelta(minutes=2))
    else:
        await feedback_timeout.process(planner, task, state, NOW)
    await feedback_timeout.recover(planner, NOW + timedelta(minutes=3))
    calendar.move_event.assert_awaited_once()
    calendar.insert.assert_not_awaited()
    assert [t['id'] for t in planner.db.list_open_tasks()] == [task['id']]
    updated = planner.get(task['id'])
    assert updated['status'] == 'scheduled' and updated['timeout_replanned']
    assert updated['event_id'] == state['event_id']
    await feedback_timeout.deliver(planner, NOW)
    await feedback_timeout.deliver(planner, NOW)
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.kwargs['requires_response']
    text = bot.send_message.await_args.args[1]
    assert '原安排' in text and '新安排' in text
    button = bot.send_message.await_args.kwargs['reply_markup']['inline_keyboard'][0][0]
    token = button['callback_data'].split(':', 1)[1]
    assert planner.db.get_task_action_state(feedback_timeout.notice_key(token))['status'] == 'unread'
    await feedback_timeout.acknowledge(planner.db, bot, token, planner.settings.telegram_chat_id, 55, NOW)
    bot.request.assert_not_awaited()
    bot.request.return_value = {'ok': True}
    for _ in range(2):
        await feedback_timeout.acknowledge(planner.db, bot, token, planner.settings.telegram_chat_id, 51, NOW)
    bot.request.assert_awaited_once()
    assert planner.db.get_task_action_state(feedback_timeout.notice_key(token))['status'] == 'read'
    assert planner.db.get_task(task['id'])['status'] == 'open'


@pytest.mark.asyncio
async def test_timeout_respects_interaction_and_reports_no_slot(setup, monkeypatch):
    from chronos import learning_calendar
    planner, task, calendar, bot, state, _ = booking(setup)
    state['feedback_interaction_until'] = (NOW + timedelta(minutes=1)).isoformat()
    planner.update(task['id'], lambda _: state)
    await feedback_timeout.process(planner, task, state, NOW)
    calendar.event.assert_not_awaited()
    monkeypatch.setattr(learning_calendar, 'find_slot', lambda *a, **k: None)
    await feedback_timeout.process(planner, task, state, NOW + timedelta(minutes=1))
    calendar.move_event.assert_not_awaited()
    await feedback_timeout.deliver(planner, NOW + timedelta(minutes=1))
    assert '截止前找不到' in bot.send_message.await_args.args[1]


@pytest.mark.asyncio
async def test_checkin_send_records_telegram_time_and_keeps_same_task_on_partial(setup):
    planner, task, calendar, bot, state, _ = booking(setup)
    state['delivery'] = 'feedback_pending'
    planner.update(task['id'], lambda _: state)
    confirmed = NOW + timedelta(minutes=2)
    bot.send_message.return_value = {'ok': True, 'result': {'message_id': 51, 'date': int(confirmed.timestamp())}}
    await planner.deliver_feedback(task, state, NOW)
    updated = planner.get(task['id'])
    assert updated['feedback_sent_at'] == confirmed.isoformat()
    assert '重新安排' in [b['text'] for b in bot.send_message.await_args.kwargs['reply_markup']['inline_keyboard'][0]]
    planner.feedback(task, state['token'], 'partial', 10)
    assert [item['id'] for item in planner.db.list_open_tasks()] == [task['id']]
    assert planner.get(task['id'])['status'] == 'queued'

@pytest.mark.asyncio
async def test_expired_card_reply_cannot_hold_newer_booking(setup):
    planner, task, calendar, bot, state, _ = booking(setup)
    planner.db.mutate_task_action_state('learning:feedback-message:50', lambda _:
                                        {'token': state['token'], 'task_id': task['id']})
    assert feedback_timeout.hold_reply(planner, task['id'], 50, NOW)
    assert planner.get(task['id'])['feedback_interaction_until'] == (NOW + timedelta(minutes=15)).isoformat()
    planner.update(task['id'], lambda old: {**old, 'status': 'scheduled'})
    assert feedback_timeout.hold_reply(planner, task['id'], 50, NOW) is False

@pytest.mark.asyncio
async def test_concurrent_task_completion_restores_already_moved_event(setup):
    planner, task, calendar, bot, state, event = booking(setup)

    async def move(event_id, body, etag):
        assert event_id == state['event_id'] and etag == event['etag']
        event.update(body, etag=etag + '-next')
        if 'chronosTimeout' in event['extendedProperties']['private']:
            planner.db.complete_task(task['id'], NOW)
    calendar.move_event.side_effect = move

    await feedback_timeout.process(planner, task, state, NOW)
    assert calendar.move_event.await_count == 2
    assert event['start']['dateTime'] == state['start']
    assert planner.get(task['id'])['status'] == 'finished'
    await feedback_timeout.deliver(planner, NOW)
    bot.send_message.assert_not_awaited()

@pytest.mark.asyncio
async def test_manual_batch_runs_before_feedback_and_ignores_future_and_reported(setup):
    planner, task, calendar, bot, state, event = booking(setup)
    state.update(status='scheduled', delivery='scheduled_sent')
    state.pop('feedback_sent_at')
    planner.update(task['id'], lambda _: state)
    for name, changes in (
        ('future', {'end': (NOW + timedelta(hours=1)).isoformat()}),
        ('reported', {'feedback': {'outcome': 'partial'}}),
        ('interactive', {'feedback_interaction_until': (NOW + timedelta(minutes=10)).isoformat()}),
        ('cancelled', {'status': 'cancelled'}),
    ):
        other = planner.db.create_task(name, None, None, NOW)
        planner.update(other['id'], lambda _: {
            **state, 'snapshot': task_fields(other), 'event_id': name, **changes})

    async def move(event_id, body, etag):
        assert event_id == state['event_id']
        event.update(body, etag='moved')
    calendar.move_event.side_effect = move
    result = await feedback_timeout.replan_unreported(planner, NOW)
    assert '已重排 1 項' in result
    calendar.move_event.assert_awaited_once()
    assert await feedback_timeout.replan_unreported(planner, NOW) == '沒有符合條件的任務。'
    await feedback_timeout.deliver(planner, NOW)
    reply = bot.send_message.await_args.args[1]
    assert '已過安排時間且未回報進度' in reply and '60 分鐘' not in reply


@pytest.mark.asyncio
async def test_command_routes_owner_only_and_normalizes_bot_suffix(system, monkeypatch):
    from unittest.mock import AsyncMock
    from chronos import main
    _, _, _, settings = system
    settings.enable_learning_calendar = True
    batch = AsyncMock(return_value='replanned')
    monkeypatch.setattr(feedback_timeout, 'replan_unreported', batch)
    command = '/replan_unreported@ChronosBot'
    assert (await main.prepare_message(command, chat_id=999, update_id=1))() != 'replanned'
    batch.assert_not_awaited()
    assert (await main.prepare_message(command, chat_id=settings.telegram_chat_id, update_id=2))() == 'replanned'
    batch.assert_awaited_once()

@pytest.mark.asyncio
async def test_manual_batch_replay_does_not_queue_a_second_no_slot_notice(setup, monkeypatch):
    from chronos import learning_calendar
    planner, task, calendar, bot, state, _ = booking(setup)
    monkeypatch.setattr(learning_calendar, 'find_slot', lambda *a, **k: None)
    assert '無法重排 1 項' in await feedback_timeout.replan_unreported(planner, NOW, update_id=42)
    assert await feedback_timeout.replan_unreported(planner, NOW, update_id=42) == '沒有符合條件的任務。'
    assert len(planner.db.get_task_action_state(feedback_timeout.NOTICES)) == 1
    calendar.move_event.assert_not_awaited()

@pytest.mark.asyncio
async def test_auto_move_retires_old_checkin_and_keeps_result_notice(setup):
    planner, task, calendar, bot, state, event = booking(setup)
    async def move(event_id, body, etag):
        event.update(body, etag='moved')
    calendar.move_event.side_effect = move

    assert await feedback_timeout.process(planner, task, state, NOW) == 'moved'
    args = bot.track_delivery.await_args
    assert args.args[0]['result']['message_id'] == state['message_id']
    assert args.kwargs['requires_reply'] is False
    await feedback_timeout.deliver(planner, NOW)
    assert bot.track_delivery.await_args.kwargs['deadline'] == args.kwargs['deadline']
    assert bot.send_message.await_args.kwargs['requires_response'] is True

@pytest.mark.asyncio
async def test_auto_move_retires_only_the_linked_course_prompt(setup):
    from chronos.course_tracking import ProgressSession, ProgressStatus
    planner, task, calendar, bot, state, event = booking(setup)
    planner.db.create_course_session(ProgressSession(
        'linked', 'database', 'Database', NOW.date(), 73, ProgressStatus.PENDING, 0,
        survey_task_id=task['id']))
    planner.db.create_course_session(ProgressSession(
        'unlinked', 'database', 'Database', NOW.date(), 74, ProgressStatus.PENDING, 0))

    async def move(event_id, body, etag):
        event.update(body, etag='moved')
    calendar.move_event.side_effect = move
    assert await feedback_timeout.process(planner, task, state, NOW) == 'moved'
    assert {call.args[0]['result']['message_id'] for call in bot.track_delivery.await_args_list} == {50, 73}
    assert planner.db.get_task_action_state('course-progress-retired:linked') == {'retired': True}
    assert planner.db.get_course_session('linked').status == ProgressStatus.PENDING
    assert planner.db.get_task_action_state('course-progress-retired:unlinked') is None
