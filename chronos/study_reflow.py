"""Preview personal calendar moves, then reconcile each approved move by version."""
from datetime import datetime, timedelta, time, timezone
import re

from .google_calendar import CalendarError
from .task_actions import task_fields


class ReflowReviewError(CalendarError):
    """Approval is stale; no Calendar writes were attempted in this call."""


def bounds(event, tz):
    start, end = event.get("start", {}), event.get("end", {})
    if start.get("dateTime") and end.get("dateTime"):
        try:
            parsed = tuple(datetime.fromisoformat(v['dateTime'].replace('Z', '+00:00')) for v in (start, end))
            if (any(v.utcoffset() is None for v in parsed)
                    or parsed[0].astimezone(timezone.utc) >= parsed[1].astimezone(timezone.utc)):
                raise ValueError()
            return tuple(v.astimezone(tz) for v in parsed)
        except (ValueError, TypeError, AttributeError):
            raise CalendarError('A calendar event has an invalid or ambiguous time. Planning paused.') from None
    if start.get("date") and end.get("date"):
        return tuple(datetime.combine(datetime.fromisoformat(v["date"]).date(), time(), tz)
                     for v in (start, end))
    raise CalendarError("A calendar event has no usable time. Earlier planning paused.")


def verified_booking(event, settings, task_id, state):
    """A course-like title is editable only with the original managed identity."""
    props = event.get("extendedProperties", {}).get("private", {})
    if (task_id is None or not state or state.get("status") != "scheduled"
            or state.get("pending_reschedule") or state.get("event_id") != event.get("id")
            or props.get("chronosTask") != str(task_id) or not state.get("token")
            or props.get("chronosToken") != state["token"]):
        return False
    try:
        expected = tuple(datetime.fromisoformat(state[k]).astimezone(settings.tz) for k in ("start", "end"))
        return bounds(event, settings.tz) == expected
    except (KeyError, TypeError, ValueError, CalendarError):
        return False


def movable(event, settings, now, *, allow_started=False, task_id=None, study_state=None):
    owner = settings.calendar_account.casefold()
    primary = settings.calendar_id.strip().casefold()
    source = event.get("_calendar_id", "").casefold()
    return (source in {primary, "primary" if primary == owner else primary}
        and event.get("creator", {}).get("email", "").casefold() == owner
        and (event.get("organizer", {}).get("self") or
             event.get("organizer", {}).get("email", "").casefold() == owner)
        and event.get("etag") and event.get("eventType", "default") == "default"
        and not event.get("recurringEventId") and not event.get("recurrence")
        and not event.get("attendees") and not event.get("attendeesOmitted")
        and event.get("start", {}).get("dateTime")
        and bounds(event, settings.tz)[1 if allow_started else 0] > now
        and 0 < (bounds(event, settings.tz)[1] - bounds(event, settings.tz)[0]).total_seconds() <= 180 * 60
        and (not re.search(r"上課|課表|課程|\b(class|lecture|laboratory)\b", event.get("summary", ""), re.I)
             or verified_booking(event, settings, task_id, study_state)))


async def preview(planner, task, state, now):
    # Import here to keep the scheduling constraints in one implementation.
    from .learning_calendar import find_slot, overlaps
    config = planner.settings
    old_start = datetime.fromisoformat(state["start"])
    horizon = now + timedelta(days=7)
    events = await planner.calendar.agenda(now, horizon)
    opaque = [e for e in events if e.get("transparency") != "transparent"]
    tasks = {t["id"]: t for t in planner.db.list_open_tasks()}
    states = {key: planner.get(key) for key in tasks}
    candidates, hard = [], []
    for event in opaque:
        window = bounds(event, config.tz)
        props = event.get("extendedProperties", {}).get("private", {})
        linked = next((key for key, s in states.items() if s and s.get("event_id") == event["id"]), None)
        eligible = movable(event, config, now, task_id=linked, study_state=states.get(linked))
        if props.get("chronosTask") or linked is not None:
            linked_state = states.get(linked) or {}
            eligible = (eligible and linked_state.get("status") == "scheduled"
                and props.get("chronosToken") == linked_state.get("token")
                and props.get("chronosTask") == str(linked)
                and window == tuple(datetime.fromisoformat(linked_state[k]) for k in ("start", "end")))
        if eligible:
            candidates.append((event, window, linked))
        else:
            hard.append(window)
    hard += [(datetime.fromisoformat(s["start"]), datetime.fromisoformat(s["end"]))
             for s in states.values() if s and s.get("start") and s["status"] == "creating"]
    original_budget = {(now + timedelta(days=i)).date().isoformat():
        sum((planner.db.get_task_action_state("learning:day:" + (now + timedelta(days=i)).date().isoformat()) or {}).values())
        for i in range(8)}
    relaxed = dict(original_budget)
    for _, window, linked in candidates:
        if linked is not None:
            day = window[0].date().isoformat()
            relaxed[day] = max(0, relaxed.get(day, 0) - states[linked]["minutes"])
    policy = planner.db.get_task_action_state("learning:course-calendar-policy")
    cursor = now
    while cursor < old_start:
        slot = find_slot(task, cursor, hard, [], config, state["minutes"], relaxed, policy,
                         window=(cursor, old_start))
        if not slot:
            return None
        displaced = [(e, w, key) for e, w, key in candidates if overlaps(*slot, [w])]
        if not displaced or len(displaced) > 5:
            cursor = slot[0] + timedelta(minutes=15)
            continue
        budget = dict(original_budget)
        for _, w, key in displaced:
            if key is not None:
                day = w[0].date().isoformat()
                budget[day] = max(0, budget.get(day, 0) - states[key]["minutes"])
        # Validate the target again with only its actual conflicts removed.
        valid = find_slot(task, now, hard, [], config, state["minutes"], budget, policy, window=slot)
        if not valid:
            cursor = slot[0] + timedelta(minutes=15)
            continue
        occupied = hard + [w for e, w, key in candidates if (e, w, key) not in displaced] + [slot]
        budget[slot[0].date().isoformat()] = budget.get(slot[0].date().isoformat(), 0) + state["minutes"]
        moves = []
        for event, window, key in displaced:
            minutes = int((window[1] - window[0]).total_seconds() / 60)
            # Personal activities stay on their original day; tracked study respects its own deadline.
            destination_task = tasks[key] if key is not None else {
                "due_at": datetime.combine(window[0].date(), time.max, config.tz).isoformat()}
            begin = max(slot[1], datetime.combine(window[0].date(), time(config.learning_start_hour), config.tz))
            stop = horizon if key is not None else datetime.combine(window[0].date() + timedelta(days=1), time(), config.tz)
            destination = find_slot(destination_task, now, occupied, [], config, minutes,
                                    budget if key is not None else {}, policy, window=(begin, stop))
            if not destination:
                break
            occupied.append(destination)
            if key is not None:
                day = destination[0].date().isoformat()
                budget[day] = budget.get(day, 0) + minutes
            moves.append({"event_id": event["id"], "etag": event["etag"],
                "title": event.get("summary", "Personal activity")[:100], "task_id": key,
                "task_token": states[key]["token"] if key is not None else None,
                "task_snapshot": task_fields(tasks[key]) if key is not None else None,
                "old_start": window[0].isoformat(), "old_end": window[1].isoformat(),
                "start": destination[0].isoformat(), "end": destination[1].isoformat()})
        if len(moves) == len(displaced):
            return slot, moves
        cursor = slot[0] + timedelta(minutes=15)
    return None


async def apply(planner, task, state, now):
    """Replay uncertain writes using an event marker; never repeat a different edit."""
    from .learning_calendar import overlaps, class_windows
    from .task_focus import validate as validate_focus
    validate_focus(planner, state)
    moves = state["calendar_moves"]
    additions = state.get('revision_additions', [])
    if state.get('task_slot'):
        from .task_slot import validate_target
        validate_target(planner, state)
    if state.get('study_revision') or (state.get('task_reflow') and additions and not state.get('revision_queued')):
        from .study_revision import validate_additions
        validate_additions(planner, state)
    marker = state["token"]
    # Re-read every event before the first write. Changed events invalidate approval.
    current = {}
    tasks = {t["id"]: t for t in planner.db.list_open_tasks()}
    agenda = None
    if state.get('task_reflow') or state.get('priority'):
        begin = min(datetime.fromisoformat(value) for value in [
            state['start'], *(m['old_start'] for m in moves), *(m['start'] for m in [*moves, *additions])])
        end = max(datetime.fromisoformat(value) for value in [
            state['end'], *(m['old_end'] for m in moves), *(m['end'] for m in [*moves, *additions])])
        agenda = await planner.calendar.agenda(begin, end, deduplicate=False)
        primary = planner.settings.calendar_id.casefold()
        account = planner.settings.calendar_account.casefold()
        writable_sources = {primary, 'primary'} if primary == account else {primary}
        owned = {event['id']: event for event in agenda
                 if event.get('_calendar_id', '').casefold() in writable_sources}
    for move in moves:
        event = owned.get(move['event_id']) if agenda is not None else await planner.calendar.event(move['event_id'])
        props = (event or {}).get("extendedProperties", {}).get("private", {})
        applied = props.get("chronosReflow") == marker
        desired = (datetime.fromisoformat(move["start"]), datetime.fromisoformat(move["end"]))
        if not event or event.get("status") == "cancelled":
            raise ReflowReviewError("A reviewed activity was removed. Reflow paused; check /plan.")
        if applied:
            if bounds(event, planner.settings.tz) != desired:
                raise ReflowReviewError("A moved activity changed again. Reflow paused; check /plan.")
        elif event.get("etag") != move["etag"] or not movable(
                {**event, "_calendar_id": planner.settings.calendar_id}, planner.settings, now,
                allow_started=bool(state.get("window_replan") and move["task_id"] is not None),
                task_id=move["task_id"], study_state=planner.get(move["task_id"]) if move["task_id"] is not None else None):
            raise ReflowReviewError("A reviewed activity changed. Reflow paused; check /plan.")
        saved = None
        if move["task_id"] is not None:
            saved = planner.get(move["task_id"])
            if (not saved or saved.get("token") != move["task_token"] or saved["status"] != "scheduled"
                    or move["task_snapshot"] != task_fields(tasks.get(move["task_id"], {}))):
                raise ReflowReviewError("A study booking changed. Reflow paused; check /plan.")
        if state.get('task_reflow'):
            from .replan_time import booking_locked
            if booking_locked(event, saved) or (not applied and not verified_booking(
                    event, planner.settings, move['task_id'], saved)):
                raise ReflowReviewError('A Chronos booking is locked or changed. Prepare a fresh proposal.')
        if state.get('priority'):
            from .task_slot import priority_movable
            if (applied or saved != state['priority_states'][str(move['task_id'])]
                    or not priority_movable(event, tasks[move['task_id']], saved, planner.settings, now)):
                raise ReflowReviewError('已審核的任務或行程有變更，請重新提出重排。')
        if state.get('study_revision') and not applied and saved != state['revision_states'][str(move['task_id'])]:
            raise ReflowReviewError('A study record changed. Prepare a fresh proposal.')
        current[move["event_id"]] = event
    days = {state["start"][:10]} | {m[k][:10] for m in moves for k in ("old_start", "start")} | {a["start"][:10] for a in additions}
    budgets = {day: dict(planner.db.get_task_action_state("learning:day:" + day) or {}) for day in days}
    for move in moves:
        if move["task_id"] is not None:
            budgets[move["old_start"][:10]].pop(move["task_token"], None)
            budgets[move["start"][:10]][move["task_token"]] = move.get("minutes", planner.get(move["task_id"])["minutes"])
    for item in additions:
        budgets[item['start'][:10]][item['token']] = item['minutes']
    if not state.get("window_replan"):
        budgets[state["start"][:10]][state["token"]] = state["minutes"]
    policy = planner.db.get_task_action_state("learning:course-calendar-policy")
    for day, bucket in budgets.items():
        classes = class_windows(datetime.fromisoformat(day).date(), planner.settings.tz, policy)
        load = sum(bucket.values()) + sum((b-a).total_seconds()/60 for a,b in classes)
        if load > planner.settings.learning_daily_minutes:
            raise ReflowReviewError("The reviewed arrangement now exceeds the daily study limit. Prepare a fresh proposal.")
    # Check destinations against all calendars again, including overlapping fixed events.
    begin = min((datetime.fromisoformat(m["start"]) for m in [*moves, *additions]),default=datetime.fromisoformat(state["start"]))
    end = max((datetime.fromisoformat(m["end"]) for m in [*moves, *additions]),default=datetime.fromisoformat(state["end"]))
    if agenda is None:
        agenda = await planner.calendar.agenda(min(begin, datetime.fromisoformat(state["start"])),
                                               max(end, datetime.fromisoformat(state["end"])))
    moving_ids = {m["event_id"] for m in moves}
    nonmoving_events = [(e, bounds(e, planner.settings.tz)) for e in agenda if not (
        e.get("id") in moving_ids and e.get("_calendar_id", "").casefold() in
        {planner.settings.calendar_id.casefold(),
         "primary" if planner.settings.calendar_id.casefold() == planner.settings.calendar_account.casefold()
         else planner.settings.calendar_id.casefold()})]
    fixed_events = [(event, window) for event, window in nonmoving_events
                    if event.get("transparency") != "transparent" and event.get('status') != 'cancelled']
    fixed = [window for _, window in fixed_events]
    if state.get('owner_window'):
        from .nightly_planning import class_blocks
        fixed+=class_blocks(datetime.fromisoformat(state['start']).date(),planner.settings,policy)
    targets = [(m["start"], m["end"]) for m in [*moves, *additions]]
    if not state.get("window_replan"):
        targets.append((state["start"], state["end"]))
    if state.get("window_replan"):
        fixed += [(datetime.fromisoformat(s["start"]), datetime.fromisoformat(s["end"]))
                  for t in tasks.values() for s in [planner.get(t["id"])]
                  if s and s.get("start") and s.get("status") == "creating"]
    expected_blockers = {(item["event_id"], item.get("calendar_id", "").casefold()): item
                         for item in [*state.get("blocked_events", []), *state.get("focus_kept", [])]}
    current_blockers = {(event.get("id"), event.get("_calendar_id", "").casefold()): (event, window)
                        for event, window in nonmoving_events}
    for identity, expected in expected_blockers.items():
        current_blocker = current_blockers.get(identity)
        expected_window = tuple(datetime.fromisoformat(expected[key]) for key in ("old_start", "old_end"))
        if (not current_blocker or current_blocker[0].get("etag") != expected.get("etag")
                or current_blocker[1] != expected_window):
            raise ReflowReviewError("A fixed activity changed. Prepare a fresh proposal.")
    unexpected = [window for event, window in fixed_events
                  if (event.get("id"), event.get("_calendar_id", "").casefold()) not in expected_blockers]
    if state.get("window_replan") and not state.get("study_revision") and overlaps(
            datetime.fromisoformat(state["start"]), datetime.fromisoformat(state["end"]), unexpected):
        raise ReflowReviewError("The requested window has a new fixed activity. Replanning paused.")
    for start, stop in targets:
        if datetime.fromisoformat(start) <= now or overlaps(datetime.fromisoformat(start), datetime.fromisoformat(stop), fixed):
            raise ReflowReviewError("A reviewed destination is now busy or has passed. Reflow paused; check /plan.")
    if state.get('revision_breaks') and any(overlaps(datetime.fromisoformat(s['start']),datetime.fromisoformat(s['end']),fixed) for s in state['revision_breaks']):
        raise ReflowReviewError('A reviewed rest break is now busy. Prepare a fresh proposal.')
    if state.get('study_revision') or state.get('task_slot') or state.get('task_reflow'):
        from .learning_calendar import find_slot
        from .backward_planning import reserved_windows
        from .nightly_planning import state_window
        pending = []
        affected = {m['task_id'] for m in [*moves, *additions]}
        pending_statuses = {'creating'} if state.get('task_reflow') else {'queued', 'planning', 'proposed', 'editing', 'creating'}
        for i in tasks:
            saved = planner.get(i) or {}
            source = state_window(saved)
            if i not in affected and saved.get('status') in pending_statuses and source.get('start') and source.get('end'):
                pending.append(tuple(datetime.fromisoformat(source[k]) for k in ('start', 'end')))
        occupied = [*fixed, *reserved_windows(planner.db), *pending]
        if state.get('task_reflow') or state.get('priority'):
            from .planning_holds import windows as held_windows
            occupied.extend(held_windows(planner.db))
            if state.get('task_reflow') == 'exclude':
                occupied.append(tuple(datetime.fromisoformat(state[k]) for k in ('start', 'end')))
        for hold in state.get('priority_holds', []):
            a, b = (datetime.fromisoformat(hold[k]) for k in ('start', 'end'))
            if overlaps(a, b, [*occupied, *class_windows(a.date(), planner.settings.tz, policy)]):
                raise ReflowReviewError('保留時段的行程或課程已變更。')
        for item in [*moves, *additions]:
            a, b = (datetime.fromisoformat(item[k]) for k in ('start', 'end'))
            minutes = int((b-a).total_seconds()/60)
            load = {day: sum(bucket.values()) for day, bucket in budgets.items()}
            if item['task_id'] is not None:
                load[a.date().isoformat()] -= minutes
            check_now = min(now, a - timedelta(minutes=10)) if state.get('task_slot') else now
            config=planner.settings.model_copy(update={'learning_start_hour':0,'learning_end_hour':24}) if state.get('owner_window') else planner.settings
            if state.get('priority') and state.get('relax_target_hours') and item['task_id'] == state['slot_target']['task_id']:
                config = config.model_copy(update={'learning_start_hour': 0, 'learning_end_hour': 24})
            if state.get('owner_window'):
                from .study_constraints import approved_window
                if not approved_window(state,a,b):raise ReflowReviewError('A reviewed slot is outside the owner window.')
            if find_slot(tasks.get(item['task_id'], {}), check_now, occupied, [], config, minutes, load, policy,
                         window=(a,b), align_minutes=not (state.get('task_slot') or state.get('owner_window')),lead_minutes=0 if state.get('owner_window') else 10) != (a,b):
                raise ReflowReviewError('Study constraints changed. Prepare a fresh proposal.')
            occupied.append((a,b))
    for move in moves:
        event = current[move["event_id"]]
        props = event.get("extendedProperties", {}).get("private", {})
        if props.get("chronosReflow") != marker:
            body = {"start": {"dateTime": move["start"], "timeZone": planner.settings.timezone},
                    "end": {"dateTime": move["end"], "timeZone": planner.settings.timezone},
                    "extendedProperties": {**event.get("extendedProperties", {}),
                        "private": {**props, "chronosReflow": marker}}}
            await planner.calendar.move_event(move["event_id"], body, move["etag"])
        record_move(planner, move)


def record_move(planner, move):
    if move["task_id"] is None:
        return
    def record():
        saved = planner.get(move["task_id"])
        if not saved or saved.get("token") != move["task_token"]:
            raise CalendarError("The moved study record changed. Check /plan.")
        days = {move["old_start"][:10], move["start"][:10]}
        buckets = {day: planner.db.get_task_action_state("learning:day:" + day) or {} for day in days}
        buckets[move["old_start"][:10]].pop(move["task_token"], None)
        buckets[move["start"][:10]][move["task_token"]] = move.get("minutes", saved["minutes"])
        for day, bucket in buckets.items():
            planner.db._save_task_action_state("learning:day:" + day, bucket)
        revised = {**saved, "start": move["start"], "end": move["end"], "minutes": move.get("minutes", saved["minutes"])}
        if 'minutes' in move:
            revised['requested_minutes'] = move['minutes']
            if 'nightly_slot' in revised:
                revised['nightly_slot'] = {k: move[k] for k in ('start', 'end')}
        planner.db._save_task_action_state(f"learning:task:{move['task_id']}", revised)
    planner.db._run_task_action(record)


async def reconcile(planner, state):
    for move in state["calendar_moves"]:
        event = await planner.calendar.event(move["event_id"])
        props = (event or {}).get("extendedProperties", {}).get("private", {})
        if props.get("chronosReflow") == state["token"]:
            if bounds(event, planner.settings.tz) != tuple(datetime.fromisoformat(move[k]) for k in ("start", "end")):
                raise CalendarError("A partially moved activity changed; reconciliation needs attention.")
            record_move(planner, move)
