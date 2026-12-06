"""Read-only Calendar reconciliation for the task list's verified bookings."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import logging
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .google_calendar import CalendarError

TAIPEI = ZoneInfo("Asia/Taipei")
PINS_KEY = "task-list:pins"
logger = logging.getLogger(__name__)


def sync_key(settings):
    scope = f"{settings.calendar_account.casefold()}\n{settings.calendar_id}"
    return "task-list:calendar:" + sha256(scope.encode()).hexdigest()


def booking_records(db, task_id, state, calendar_id, backward_plans):
    if state.get("calendar_id", calendar_id) != calendar_id or not state.get("token"):
        return []
    if state.get("status") in {"scheduled", "awaiting_feedback"}:
        sessions = [state, *state.get("reset_remaining_sessions", [])]
        return [booking(session, task_id) for session in sessions if session.get("event_id") and session.get("token")]
    if state.get("status") != "backward_managed":
        return []
    token = state["token"]
    if token not in backward_plans:
        backward_plans[token] = db.get_task_action_state("backward:plan:" + token) or {}
    plan = backward_plans[token]
    if plan.get("status") not in {"created", "creating", "partial"} or plan.get("calendar_id", calendar_id) != calendar_id:
        return []
    step = next((index for index, child_id in plan.get("children", {}).items()
                 if str(child_id) == task_id), None)
    if step is None:
        return []
    return [
        booking({**slot, "event_id": event_id, "token": token}, task_id, kind="backward")
        for index, slot in enumerate(plan.get("slots", []))
        if str(slot["step"]) == step and (event_id := plan.get("events", {}).get(str(index)))
    ]


def booking(session, task_id, *, kind="learning"):
    # Successful local moves and replacements supersede older remote observations.
    return [session["event_id"], session["token"], session.get("start"), session.get("end"), task_id, kind]


def display_booking(bookings, observations):
    slots = []
    cancelled = 0
    for identity in bookings:
        remote = observations.get(identity[0])
        if remote and remote["booking"] == identity:
            if remote.get("cancelled"):
                cancelled += 1
                continue
            slot = remote.get("slot")
        elif identity[2] and identity[3]:
            slot = {"start": identity[2], "end": identity[3]}
        else:
            slot = None
        if not slot:
            return None, False
        slots.append(slot)
    if not slots:
        return None, bool(cancelled)
    try:
        # Compare Taipei days first, with an all-day date preceding timed slots.
        return min(slots, key=lambda slot: (local_day(slot["start"]), slot["start"])), False
    except (ValueError, TypeError, OverflowError):
        return None, False


def local_day(value):
    if len(value) == 10:
        return date.fromisoformat(value)
    return datetime.fromisoformat(value).astimezone(TAIPEI).date()


def hidden(task, now):
    visibility = task.get("_task_list_visibility")
    if not visibility or visibility["pinned"] or not visibility["start"]:
        return False
    today = now.astimezone(TAIPEI).date()
    deadline = task.get("due_at") or (task.get("timing") or {}).get("due_date")
    try:
        if deadline:
            if len(deadline) == 10:
                if date.fromisoformat(deadline) < today:
                    return False
            else:
                due = datetime.fromisoformat(deadline)
                if (due if due.tzinfo else due.replace(tzinfo=TAIPEI)) < now:
                    return False
        return (local_day(visibility["start"]) - today).days >= visibility["days"]
    except (ValueError, TypeError, OverflowError):
        return False


def remote_time(value):
    if value.get("date"):
        return date.fromisoformat(value["date"]).isoformat()
    instant = datetime.fromisoformat(value["dateTime"])
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=ZoneInfo(value["timeZone"]))
    return instant.isoformat()


def observe(event, identity):
    if event.get("status") == "cancelled":
        return {"booking": identity, "cancelled": True}
    private = (event.get("extendedProperties") or {}).get("private") or {}
    if identity[5] == "backward":
        verified = private.get("chronosBackward") == identity[1]
    else:
        verified = private.get("chronosTask") == identity[4] and private.get("chronosToken") == identity[1]
    if not verified:
        return None
    if event.get("recurrence"):
        # The series start is not the execution date of a specific recurrence.
        return {"booking": identity, "verified": True}
    try:
        start, end = (remote_time(event[field]) for field in ("start", "end"))
        if len(start) == 10 and len(end) == 10:
            valid = start < end
        elif len(start) != 10 and len(end) != 10:
            valid = datetime.fromisoformat(start) < datetime.fromisoformat(end)
        else:
            valid = False
        if valid:
            return {"booking": identity, "slot": {"start": start, "end": end}}
    except (ValueError, KeyError, TypeError, AttributeError, ZoneInfoNotFoundError):
        pass
    return None


async def sync_task_calendar(db, calendar, settings, *, now=None):
    if not settings.enable_learning_calendar or not calendar.configured():
        return
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    key = sync_key(settings)
    interval = timedelta(hours=settings.calendar_task_sync_hours)

    def ready(state):
        return all(state.get(field, "") <= now.isoformat() for field in ("next_attempt", "lease_until"))

    if not ready(db.get_task_action_state(key) or {}):
        return
    lease = uuid4().hex
    claimed = db.mutate_task_action_state(key, lambda old: {
        **(old or {}), "lease": lease, "lease_until": (now + timedelta(minutes=3)).isoformat(),
    } if ready(old or {}) else old)
    if claimed.get("lease") != lease:
        return

    def finish(changes):
        db.mutate_task_action_state(key, lambda old: {
            **old, **changes, "lease": "", "lease_until": "",
        } if old and old.get("lease") == lease else old)

    try:
        bookings, backward_plans = {}, {}
        for task in db.list_open_tasks():
            task_id = str(task["id"])
            state = db.get_task_action_state("learning:task:" + task_id) or {}
            for identity in booking_records(db, task_id, state, settings.calendar_id, backward_plans):
                bookings[identity[0]] = identity

        observations = {
            event_id: observation for event_id, observation in claimed.get("observations", {}).items()
            if observation["booking"] == bookings.get(event_id)
        }
        token = claimed.get("sync_token")
        if bookings:
            targets = set(bookings)
            async with asyncio.timeout(120):
                if not token:
                    await calendar.verify_owner()
                try:
                    events, next_token = await calendar.task_event_changes(targets, token)
                except CalendarError as error:
                    if error.status != 410 or not token:
                        raise
                    await calendar.verify_owner()
                    token = None
                    events, next_token = await calendar.task_event_changes(targets, None)
            for event_id, identity in bookings.items():
                event = events.get(event_id)
                if event is not None:
                    observation = observe(event, identity)
                    if observation is not None:
                        observations[event_id] = observation
                elif not token:
                    previous = observations.get(event_id, {})
                    # A complete scan can confirm a verified booking disappeared.
                    # A legacy ID that was never seen remotely stays visible and unverified.
                    observations[event_id] = {"booking": identity}
                    if previous.get("slot") or previous.get("verified") or previous.get("cancelled"):
                        observations[event_id]["cancelled"] = True
        else:
            next_token = None
    except (CalendarError, TimeoutError) as error:
        failures = min(claimed.get("failures", 0) + 1, 6)
        delay = min(interval, timedelta(minutes=15 * 2 ** (failures - 1)))
        finish({"failures": failures, "next_attempt": (now + delay).isoformat()})
        logger.warning("Task Calendar sync deferred (%s, status=%s)", type(error).__name__,
                       getattr(error, "status", None))
        return

    finish({"observations": observations, "sync_token": next_token, "failures": 0,
            "last_success": now.isoformat(), "next_attempt": (now + interval).isoformat()})
    return observations
