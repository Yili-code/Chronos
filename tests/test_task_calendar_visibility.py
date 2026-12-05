from copy import deepcopy
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from chronos import main
from chronos.db import Database
from chronos.google_calendar import CalendarError, GoogleCalendar
from chronos.settings import Settings
from chronos.task_calendar_visibility import PINS_KEY, TAIPEI, sync_key, sync_task_calendar
from chronos.tasks import TaskService, format_tasks

NOW = datetime(2026, 12, 5, 23, 59, tzinfo=TAIPEI)


@pytest.fixture
def local(tmp_path):
    settings = Settings(_env_file=None, enable_learning_calendar=True, calendar_account="owner@example.test",
                        calendar_client_id="test", calendar_client_secret="test", calendar_refresh_token="test")
    db = Database(tmp_path / "tasks.db")
    db.initialize()
    return db, settings, TaskService(db, TAIPEI, settings=settings)


def book(local, title, days=None, *, timing=None, due=None):
    db, settings, tasks = local
    task = tasks.create(title, due_at=due, timing=timing)
    if days is not None:
        start = NOW + timedelta(days=days)
        db.mutate_task_action_state(f"learning:task:{task['id']}", lambda _: {
            "status": "scheduled", "event_id": f"event-{task['id']}", "token": f"token-{task['id']}",
            "calendar_id": settings.calendar_id,
            "start": start.isoformat(), "end": (start + timedelta(minutes=30)).isoformat(),
        })
    return task


def render(local, now=NOW):
    return format_tasks(local[2].list_open(for_display=True), TAIPEI, now=now)


def test_day_window_preserves_positions_and_all_records(local):
    db, _, tasks = local
    near = book(local, "near work", 14, timing={"event": "2027-01-30"})
    boundary = book(local, "boundary work", 15, timing={"content": "keep this", "estimated_minutes": 90})
    far = book(local, "far work", 30)
    free = book(local, "unscheduled work", timing={"scheduled": "2027-01-30"})
    book(local, "undated work")
    book(local, "overdue deadline", 30, due=NOW - timedelta(minutes=1))
    book(local, "overdue execution", -1)
    pinned = book(local, "pinned work", 30)
    db.mutate_task_action_state(PINS_KEY, lambda _: {str(pinned["id"]): True})
    done = book(local, "completed work", 15)
    tasks.complete(done["id"])

    before = deepcopy([db.get_task(task["id"]) for task in (near, boundary, far, free, done)])
    original_booking = db.get_task_action_state(f"learning:task:{boundary['id']}")
    first = render(local)
    assert all(title in first for title in (
        "near work", "unscheduled work", "undated work", "overdue deadline", "overdue execution", "pinned work"))
    assert all(title not in first for title in ("boundary work", "far work", "completed work"))
    original_position = next(i for i, task in enumerate(tasks.list_open(), 1) if task["id"] == free["id"])
    assert f"{original_position}. <b>unscheduled work</b>" in first
    after = render(local, NOW + timedelta(minutes=1))
    assert after.count("boundary work") == 1 and "keep this" in after
    assert "completed work" not in after
    assert [db.get_task(task["id"]) for task in (near, boundary, far, free, done)] == before
    assert db.get_task_action_state(f"learning:task:{boundary['id']}") == original_booking


def test_utc_and_all_day_use_taipei_natural_day(local):
    task = book(local, "UTC start", 15)
    db, settings, _ = local
    key = f"learning:task:{task['id']}"
    db.mutate_task_action_state(key, lambda state: {
        **state, "start": "2026-12-19T16:00:00+00:00", "end": "2026-12-19T17:00:00+00:00"})
    assert "UTC start" not in render(local)
    settings.task_list_calendar_days = 16
    assert "UTC start" in render(local)


def remote(task, start, end, **fields):
    return {
        "id": f"event-{task['id']}", "start": start, "end": end,
        "extendedProperties": {"private": {
            "chronosTask": str(task["id"]), "chronosToken": f"token-{task['id']}",
        }},
        **fields,
    }


@pytest.mark.asyncio
async def test_sync_pages_retry_move_and_cancel(local):
    db, settings, _ = local
    task = book(local, "remote work", 30)
    event_id = f"event-{task['id']}"
    task_before = db.get_task(task["id"])
    responses = iter([
        {"id": settings.calendar_account},
        {"accessRole": "owner", "nextPageToken": "second", "items": [
            remote(task, {"date": "2026-12-19"}, {"date": "2026-12-20"}),
        ]},
        {"accessRole": "owner", "nextSyncToken": "initial"},
        {"accessRole": "owner", "nextPageToken": "incomplete", "items": [
            remote(task, {"date": "2027-01-06"}, {"date": "2027-01-07"}),
        ]},
        503,
        {"accessRole": "owner", "nextSyncToken": "moved", "items": [
            remote(task, {"dateTime": "2027-01-06T10:00:00", "timeZone": "Asia/Taipei"},
                   {"dateTime": "2027-01-06T11:00:00", "timeZone": "Asia/Taipei"}),
        ]},
        {"accessRole": "owner", "nextSyncToken": "deleted", "items": [
            {"id": event_id, "status": "cancelled"},
        ]},
    ])
    requests = []

    def transport(request):
        requests.append(request)
        assert request.method == "GET"
        data = next(responses)
        return httpx.Response(data if isinstance(data, int) else 200, json={} if isinstance(data, int) else data)

    def client():
        calendar = GoogleCalendar(settings, transport=httpx.MockTransport(transport))
        calendar.token = AsyncMock(return_value="test")
        return calendar

    calendar = client()
    await sync_task_calendar(db, calendar, settings, now=NOW)
    assert "remote work" in render(local) and "全天" in render(local)
    assert requests[2].url.params["pageToken"] == "second"
    await sync_task_calendar(db, client(), settings, now=NOW + timedelta(hours=5))
    assert len(requests) == 3

    await sync_task_calendar(db, calendar, settings, now=NOW + timedelta(hours=6))
    assert "remote work" in render(local)
    assert db.get_task_action_state(sync_key(settings))["sync_token"] == "initial"
    assert requests[4].url.params["syncToken"] == "initial"
    await sync_task_calendar(db, calendar, settings, now=NOW + timedelta(hours=6, minutes=5))
    assert len(requests) == 5
    await sync_task_calendar(db, calendar, settings, now=NOW + timedelta(hours=6, minutes=15))
    assert "remote work" not in render(local)

    await sync_task_calendar(db, calendar, settings, now=NOW + timedelta(hours=12, minutes=15))
    assert "remote work" in render(local) and "還沒安排" in render(local)
    assert db.get_task(task["id"]) == task_before
    assert all("privateExtendedProperty" not in r.url.params for r in requests)


@pytest.mark.asyncio
async def test_expired_token_and_local_write_supersede_remote(local):
    db, settings, _ = local
    task = book(local, "changed booking", 30)
    calendar = GoogleCalendar(settings)
    calendar.verify_owner = AsyncMock()
    event = remote(task, {"date": "2026-12-10"}, {"date": "2026-12-11"})
    calendar.task_event_changes = AsyncMock(side_effect=[
        ({event["id"]: event}, "first"),
        CalendarError("expired", 410),
        ({event["id"]: event}, "new"),
    ])
    await sync_task_calendar(db, calendar, settings, now=NOW)
    assert "changed booking" in render(local)
    await sync_task_calendar(db, calendar, settings, now=NOW + timedelta(hours=6))
    assert [call.args[1] for call in calendar.task_event_changes.await_args_list] == [None, "first", None]

    start = NOW + timedelta(days=40)
    db.mutate_task_action_state(f"learning:task:{task['id']}", lambda old: {
        **old, "start": start.isoformat(), "end": (start + timedelta(hours=1)).isoformat(),
    })
    assert "changed booking" not in render(local)


@pytest.mark.asyncio
async def test_tasks_command_uses_no_provider_and_keeps_hidden_actionable(local, monkeypatch):
    db, settings, tasks = local
    task = book(local, "hidden first", 30, due=NOW + timedelta(days=45))
    other = book(local, "second task")
    monkeypatch.setattr(main, "db", db)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "tasks", tasks)
    monkeypatch.setattr(main, "ai", Mock(spec_set=[]))
    monkeypatch.setattr(main, "format_tasks", lambda *args, **kwargs: format_tasks(*args, **kwargs, now=NOW))
    monkeypatch.setattr(main.google_calendar, "request", AsyncMock(side_effect=AssertionError("Unexpected Calendar call")))

    # Pin a distant task to make its state visible independently of the host date.
    assert "固定顯示" in await main.handle_message(f"/pin #{task['id']}")
    assert str(task["id"]) in db.get_task_action_state(PINS_KEY)
    assert "hidden first" in await main.handle_message("/tasks")
    assert "恢復依日期" in await main.handle_message(f"/unpin #{task['id']}")
    response = await main.handle_message("/tasks")
    assert "hidden first" not in response
    assert "2. <b>second task</b>" in response
    await main.handle_message("/done 2")
    assert db.get_task(other["id"])["status"] == "done"
    assert db.get_task(task["id"])["status"] == "open"


@pytest.mark.asyncio
async def test_recurrence_and_backward_plan_use_only_verified_execution_slots(local):
    db, settings, tasks = local
    recurring = book(local, "recurring task", 30)
    child = book(local, "backward child")
    parent = book(local, "backward parent", timing={"event": "2027-02-06"})
    for task in (child, parent):
        db.mutate_task_action_state(f"learning:task:{task['id']}", lambda _: {
            "status": "backward_managed", "token": "plan-token",
        })
    db.mutate_task_action_state("backward:plan:plan-token", lambda _: {
        "status": "created", "children": {"0": child["id"]},
        "events": {"0": "plan-event", "1": "buffer-event"},
        "slots": [
            {"step": 0, "start": "2027-01-04T10:00:00+08:00", "end": "2027-01-04T11:00:00+08:00"},
            {"step": -1, "start": "2026-12-06T10:00:00+08:00", "end": "2026-12-06T11:00:00+08:00"},
        ],
    })
    assert "backward child" not in render(local)
    assert "backward parent" in render(local)
    recurring_event = remote(recurring, {"date": "2027-01-04"}, {"date": "2027-01-05"},
                             recurrence=["RRULE:FREQ=WEEKLY"])
    calendar = GoogleCalendar(settings)
    calendar.verify_owner = AsyncMock()
    calendar.task_event_changes = AsyncMock(return_value=({
        recurring_event["id"]: recurring_event,
        "plan-event": {"id": "plan-event", "start": {"date": "2026-12-19"}, "end": {"date": "2026-12-20"},
                       "extendedProperties": {"private": {"chronosBackward": "plan-token"}}},
    }, "first"))

    await sync_task_calendar(db, calendar, settings, now=NOW)

    calendar.task_event_changes.assert_awaited_once_with({recurring_event["id"], "plan-event"}, None)
    assert "recurring task" in render(local)
    assert "backward child" in render(local)
    assert len(tasks.list_open()) == 3


@pytest.mark.asyncio
async def test_full_sync_missing_legacy_id_keeps_task_visible_and_concurrent_tick_skips(local):
    import asyncio

    db, settings, _ = local
    task = book(local, "legacy booking", 30)
    db.mutate_task_action_state(f"learning:task:{task['id']}", lambda old: {
        key: value for key, value in old.items() if key != "calendar_id"
    })
    calendar = GoogleCalendar(settings)
    calendar.verify_owner = AsyncMock()
    entered, release = asyncio.Event(), asyncio.Event()

    async def list_changes(*_):
        entered.set()
        await release.wait()
        return {}, "full"

    calendar.task_event_changes = AsyncMock(side_effect=list_changes)
    first = asyncio.create_task(sync_task_calendar(db, calendar, settings, now=NOW))
    await entered.wait()
    try:
        await sync_task_calendar(db, calendar, settings, now=NOW)
        assert "legacy booking" not in render(local)
    finally:
        release.set()
        await first

    calendar.task_event_changes.assert_awaited_once()
    assert "legacy booking" in render(local)
    assert db.get_task(task["id"])["status"] == "open"
