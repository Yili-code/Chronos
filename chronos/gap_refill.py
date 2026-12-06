"""Fill one released work interval using the existing slot and booking paths."""
from datetime import datetime, timedelta
from html import escape
import re
from uuid import uuid4

from .backward_planning import reserved_windows
from .google_calendar import CalendarError
from .learning_calendar import find_slot, short_task_windows
from .nightly_planning import class_blocks, deadline, eligible
from .study_reflow import bounds
from .task_actions import task_fields
from .task_slot import priority_movable


def keep_free(text):
    return bool(re.search(r'休息|留(?:白|空)|保留.{0,8}空檔|空檔.{0,8}保留|(?:不要|不用|別).{0,8}(?:排|填)|keep.{0,12}free', text, re.I))


def fixed_work(task):
    return bool((task.get('timing') or {}).get('event') or re.search(
        r'課程|上課|課表|會議|競賽|比賽|決賽|工作坊|\b(?:meeting|class|lecture|competition|workshop)\b',
        task['title'], re.I))



def released(before, after=None):
    start, end = before
    if after is None or after[0] >= end or after[1] <= start:
        return [before]
    return [(a, b) for a, b in ((start, min(end, after[0])), (max(start, after[1]), end)) if a < b]


def interval(state):
    return tuple(datetime.fromisoformat(state[key]) for key in ('start', 'end'))


def available_label(window):
    return f'{window[0]:%m/%d %H:%M}–{window[1]:%H:%M}'


async def fill(planner, source_id, windows, now, *, keep=False):
    """Called after a verified release, with the shared Calendar writer lease held."""
    cfg = planner.settings
    windows = [(max(now, a), b) for a, b in windows if b > now]
    if not windows:
        return ''
    gap = '、'.join(map(available_label, windows))
    if keep or not cfg.learning_auto_accept:
        return f'\n原時段 {gap} 已釋出，這次不補排。'

    from .study_reschedule import reschedule
    from .split_work import MIN_BLOCK, allocate, budgets_for, confirm, constraints, make_draft, reservations
    begin, end = windows[0][0], windows[-1][1]
    try:
        await planner.calendar.verify_owner()
        events = await planner.calendar.agenda(begin, end)
        busy = [bounds(event, cfg.tz) for event in events
                if event.get('transparency') != 'transparent' and event.get('status') != 'cancelled']
        policy = planner.db.get_task_action_state('learning:course-calendar-policy')
        busy.extend(reserved_windows(planner.db))
        day = begin.date()
        while day <= end.date():
            busy.extend(class_blocks(day, cfg, policy))
            busy.extend(short_task_windows(day, cfg.tz, 30))
            day += timedelta(days=1)
        open_windows = windows
        for block in busy:
            open_windows = [part for window in open_windows for part in released(window, block)]
        if not open_windows:
            return '\n原時段仍有其他行程或保留時段，目前沒有可補排的空檔。'
        gap = '、'.join(map(available_label, open_windows))
        budget = budgets_for(planner.db, begin, end)
        queue = planner.db.get_task_action_state('learning:proposal-queue') or {}
        rank = {task_id: pos for pos, task_id in enumerate(queue.get('requested_task_ids', []))}
        candidates = []
        for task in planner.db.list_open_tasks():
            timing = task.get('timing') or {}
            state = planner.get(task['id']) or {}
            if task['id'] == source_id or fixed_work(task) or not eligible(task, {}, now) or any(
                    timing.get(k) or state.get(k) for k in (
                    'event', 'locked', 'pinned', 'owner_window', 'requested_window',
                    'dependencies', 'depends_on', 'pending_reschedule', 'timeout_move',
                    'reset_remaining_sessions', 'split_operation', 'unplanned_minutes')):
                continue
            if timing.get('scheduled') or state.get('calendar_moves') or state.get('recovery_booking'):
                continue
            scheduled = state.get('status') == 'scheduled'
            if state and not scheduled and state.get('status') not in {'queued', 'needs_replan', 'no_slot'}:
                continue
            minutes = state.get('minutes') or state.get('requested_minutes') or timing.get('estimated_minutes')
            if type(minutes) is not int or not 10 <= minutes <= 180:
                continue
            if scheduled and not state.get('event_id'):
                continue
            limits = interval(state)[0] if scheduled else end
            if limits <= begin:
                continue
            booked = budget.copy()
            if scheduled:
                day = interval(state)[0].astimezone(cfg.tz).date().isoformat()
                booked[day] = max(0, booked.get(day, 0) - minutes)
            reserved = reservations(planner, task['id'])
            for start, stop in windows:
                window = start, min(stop, limits)
                if window[0] >= window[1]:
                    continue
                # Keep the normal scheduling lead time and respect the existing slot constraints.
                floor = max(window[0], now + timedelta(minutes=10))
                rounded = floor.replace(second=0, microsecond=0)
                if rounded < floor:
                    rounded += timedelta(minutes=1)
                slot = find_slot(task, now, busy, reserved, cfg, minutes, booked, policy,
                                 window=(rounded, window[1]), align_minutes=False)
                partial = None
                if not slot and not scheduled and (timing.get('allow_split') is True or state.get('allow_split') is True):
                    blocks, missing = allocate(task, now, (rounded, window[1]), [*busy, *reserved],
                                               cfg, minutes, booked, policy)
                    if blocks and missing >= MIN_BLOCK:
                        partial = blocks, missing
                        slot = blocks[0][:2]
                if slot:
                    due = deadline(task, cfg) or now + timedelta(days=3650)
                    candidates.append((due, rank.get(task['id'], len(rank)), partial is not None, task['id'], task, state, slot, minutes, partial))
                    break
        for _, _, _, task_id, task, state, slot, minutes, partial in sorted(candidates, key=lambda value: value[:4]):
            start, end = slot
            if state.get('status') == 'scheduled':
                event = await planner.calendar.event(state['event_id'])
                if not event or not priority_movable(event, task, state, cfg, now):
                    continue
                await reschedule(planner, task_id, state['token'], f'{start:%Y-%m-%d %H:%M} {minutes}',
                                 now, refill=False)
            else:
                token = uuid4().hex
                proposed = {**state, 'token': token, 'status': 'creating', 'snapshot': task_fields(task),
                            'start': start.isoformat(), 'end': end.isoformat(), 'minutes': minutes,
                            'approved_at': now.isoformat(), 'auto_accepted': True, 'exact_slot': True}
                if partial:
                    blocks, missing = partial
                    draft = make_draft(task, now, blocks, missing, token, constraints(planner))
                    proposed.update(status='no_slot', minutes=minutes, split_draft=draft)
                def claim():
                    live = planner.db.get_task(task_id)
                    if ((planner.get(task_id) or {}) != state or not live or live['status'] != 'open'
                            or task_fields(live) != proposed['snapshot']):
                        return False
                    planner.db._save_task_action_state(f'learning:task:{task_id}', proposed)
                    return True
                if not planner.db._run_task_action(claim):
                    continue
                if partial:
                    writer = planner.db.get_task_action_state('learning:tick')
                    result = await confirm(planner, task, proposed, now, writer_claim=writer['claim'])
                    operation = planner.db.get_task_action_state('learning:split:' + token) or {}
                    if operation.get('status') == 'completed':
                        return '\n\n【新安排】\n' + escape(result) + '\n\n【安排原因】\n這項待辦允許拆分，部分工作可在空檔完成。'
                    return f'\n{gap} 已空出。{escape(result)}'
                await planner.book(task, proposed, now)
            current = planner.get(task_id) or {}
            if current.get('status') == 'scheduled' and interval(current) == slot:
                return (f'\n\n【新安排】\n{available_label(slot)}｜{escape(task["title"])}'
                        '\n\n【安排原因】\n這項待辦符合空檔長度及排程限制，並依截止時間排序。')
            if current.get('pending_reschedule') or current.get('status') == 'creating':
                return f'\n{gap} 已空出，新安排仍待 Calendar 核對。'
    except CalendarError:
        return f'\n{gap} 已空出，新安排未能核對，請查看 Calendar。'
    return f'\n{gap} 已空出，目前沒有合適的待辦。'


async def reconcile_external(planner, observations, now):
    """Apply a verified remote release from the existing incremental Calendar sync."""
    from .task_calendar_visibility import booking
    from .replan_time import booking_locked
    from .calendar_ownership import owned_single_event

    cfg = planner.settings
    now = now.astimezone(cfg.tz)
    if not cfg.learning_auto_accept:
        return None
    db = planner.db
    for event_id, observation in observations.items():
        identity = observation['booking']
        if identity[5] != 'learning' or not (observation.get('slot') or observation.get('cancelled')):
            continue
        task_id = int(identity[4])
        state = planner.get(task_id) or {}
        if (state.get('status') != 'scheduled' or not state.get('event_id')
                or booking(state, str(task_id)) != identity or any(state.get(k) for k in (
                    'pending_reschedule', 'timeout_move', 'reset_remaining_sessions', 'split_operation',
                    'unplanned_minutes', 'locked', 'pinned'))):
            continue
        before = interval(state)
        slot = observation.get('slot')
        if slot and any(len(slot[key]) == 10 for key in ('start', 'end')):
            continue
        after = interval(slot) if slot else None
        windows = released(before, after)
        if not any(end > now for _, end in windows):
            continue
        task = db.get_task(task_id)
        if not task or task['status'] != 'open' or fixed_work(task) or not eligible(task, {}, now):
            continue
        claim = uuid4().hex
        lease = db.mutate_task_action_state('learning:tick', lambda old: {
            'claim': claim, 'until': (now + timedelta(minutes=10)).isoformat()
        } if not old or datetime.fromisoformat(old['until']) <= now else old)
        if lease['claim'] != claim:
            return None
        try:
            await planner.calendar.verify_owner()
            event = await planner.calendar.event(event_id)
            if after:
                # The fresh resource must still match the incremental change.
                props = (event or {}).get('extendedProperties', {}).get('private', {})
                if (not event or event.get('id') != event_id or not owned_single_event(event, cfg)
                        or booking_locked(event, state) or props.get('chronosTask') != str(task_id)
                        or props.get('chronosToken') != state['token'] or bounds(event, cfg.tz) != after):
                    continue
            elif event and event.get('status') != 'cancelled':
                continue

            def record():
                live = db.get_task(task_id)
                current = planner.get(task_id)
                days = {x[0].astimezone(cfg.tz).date().isoformat() for x in (before, after) if x}
                budgets = {day: db.get_task_action_state('learning:day:' + day) or {} for day in days}
                if not live or live['status'] != 'open' or current != state:
                    return False
                source_day = before[0].astimezone(cfg.tz).date().isoformat()
                budgets[source_day].pop(state['token'], None)
                updated = {**state, 'status': 'cancelled'} if not after else {**state, **slot}
                if after:
                    updated['start'], updated['end'] = (value.astimezone(cfg.tz).isoformat() for value in after)
                    updated['minutes'] = round((after[1] - after[0]).total_seconds() / 60)
                    budgets[updated['start'][:10]][state['token']] = updated['minutes']
                db._save_task_action_state(f'learning:task:{task_id}', updated)
                for day, budget in budgets.items():
                    db._save_task_action_state('learning:day:' + day, budget)
                return True

            if db._run_task_action(record):
                verb = '已調整' if after else '已取消'
                return f'Calendar 上「{escape(task["title"])}」的原安排{verb}。' + await fill(planner, task_id, windows, now)
        except CalendarError:
            continue
        finally:
            db.mutate_task_action_state('learning:tick', lambda old:
                {**old, 'until': now.isoformat()} if old and old.get('claim') == claim else old)
    return None
