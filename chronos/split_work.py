"""Review and book multiple blocks for one unscheduled task."""
from datetime import datetime, timedelta
from hashlib import sha256
from html import escape
import time
from uuid import uuid4

from .backward_planning import reserved_windows
from .google_calendar import CalendarError
from .learning_calendar import find_slot
from .study_reset import constraints, execute
from .task_actions import task_fields

MIN_BLOCK = 15


def allocate(task, now, window, busy, settings, minutes, budgets, policy, *, block_limit=180):
    """Fill early openings while retaining enough minutes for a final block."""
    blocks = []
    remaining = minutes
    begin, limit = window
    while remaining >= MIN_BLOCK:
        first = find_slot(task, now, busy, [], settings, MIN_BLOCK, budgets, policy, window=(begin, limit))
        if not first:
            break
        start, stop = first
        for length in range(min(remaining, block_limit), MIN_BLOCK - 1, -1):
            if 0 < remaining - length < MIN_BLOCK:
                continue
            end = start + timedelta(minutes=length)
            if end <= limit and find_slot(task, now, busy, [], settings, length, budgets, policy,
                                          window=(start, end)) == (start, end):
                stop = end
                break
        length = int((stop - start).total_seconds() / 60)
        blocks.append((start, stop, length))
        day = start.date().isoformat()
        budgets[day] = budgets.get(day, 0) + length
        begin = stop
        remaining -= length
    return blocks, remaining


def card(planner, task, state, text, actions):
    buttons = planner.buttons(task["id"], state, actions)
    return {"messages": [{"text": text, "parse_mode": "HTML",
                          "reply_markup": {"inline_keyboard": [[button] for button in buttons]},
                          "learning_proposal": {"task_id": task["id"], "token": state["token"],
                                                "status": state["status"]}}]}


def block_lines(sessions):
    lines = []
    for session in sessions:
        start, end = (datetime.fromisoformat(session[k]) for k in ("start", "end"))
        lines.append(f"• {start:%m/%d %H:%M}–{end:%H:%M}（{session['minutes']} 分鐘）")
    return lines


def budgets_for(db, begin, end):
    days = [(begin.date() + timedelta(days=offset)).isoformat()
            for offset in range((end.date() - begin.date()).days + 1)]
    return {day: sum((db.get_task_action_state("learning:day:" + day) or {}).values()) for day in days}

def reservations(planner, task_id):
    from .nightly_planning import state_window

    windows = []
    for task in planner.db.list_open_tasks():
        other = planner.get(task["id"]) if task["id"] != task_id else None
        if other and other["status"] in {"queued", "planning", "proposed", "editing", "creating"}:
            slot = state_window(other)
            if slot.get("start") and slot.get("end"):
                windows.append(tuple(datetime.fromisoformat(slot[k]) for k in ("start", "end")))
    return windows


async def preview(planner, task, state, now, *, placement=None):
    search = state.get("availability_search")
    if state["status"] not in {"no_slot", "proposed", "editing"} or state["minutes"] < 2 * MIN_BLOCK:
        return "目前沒有可分次安排的時段。請查看 /plan。"
    alternatives = [("retry", "Replan"), ("postpone", "Defer")]
    cfg = constraints(planner)
    if placement is not None:
        blocks, missing = placement
    else:
        if not search:
            return "原搜尋範圍已無法取得。請指定希望分次安排的日期。"
        begin, end = (datetime.fromisoformat(search[k]) for k in ("start", "end"))
        begin = max(now, begin)
        if begin >= end:
            return card(planner, task, state, "原搜尋時段已過。請重新安排。", alternatives)
        await planner.calendar.verify_owner()
        busy = [*await planner.calendar.busy(begin, end), *reserved_windows(planner.db)]
        budget = budgets_for(planner.db, begin, end)
        blocks, missing = allocate(task, now, (begin, end),
            [*busy, *reservations(planner, task["id"])], planner.settings, state["minutes"],
            budget, cfg["course_policy"])
    if not blocks:
        return card(planner, task, state, "原時段內沒有可安排的空檔。請調整時長或指定更大的時段。", alternatives)
    if not missing and len(blocks) == 1:
        return card(planner, task, state, "目前已有連續空檔，可以重新安排。", alternatives)
    token = uuid4().hex
    draft = make_draft(task, now, blocks, missing, token, cfg, owner_placement=placement is not None)
    sessions = draft["sessions"]
    saved = planner.update(task["id"], lambda old: {
        **old, "status": "no_slot", "token": token, "split_draft": draft, "delivery": "proposal_sent"
    } if old == state else old)
    if ((saved or {}).get("split_draft") or {}).get("token") != token:
        return "原安排已更新。請使用最新卡片。"
    scheduled = state["minutes"] - missing
    label = f"先排 {scheduled} 分鐘" if missing else "確認分次安排"
    detail = (f"可先安排 {scheduled}／{state['minutes']} 分鐘，剩下 {missing} 分鐘待排。"
              if missing else f"合計 {scheduled} 分鐘。")
    text = "\n".join([f"<b>分次安排</b>｜{escape(task['title'])}", *block_lines(sessions),
                      detail, "確認後才加入 Calendar。"])
    return card(planner, task, saved, text, [("splitconfirm", label), *alternatives])


def make_draft(task, now, blocks, missing, token, cfg, *, owner_placement=False):
    sessions = [{"task_id": task["id"], "title": task["title"], "start": start.isoformat(),
                 "end": stop.isoformat(), "minutes": length, "original_minutes": length,
                 "token": sha256(f"split-token:{token}:{index}".encode()).hexdigest()[:32],
                 "event_id": sha256(f"chronos-split:{token}:{index}".encode()).hexdigest()}
                for index, (start, stop, length) in enumerate(blocks)]
    return {"token": token, "sessions": sessions, "constraints": cfg, "snapshot": task_fields(task),
             "owner_placement": owner_placement,
             "unplanned_minutes": missing,
             "expires_at": (now + timedelta(minutes=15)).isoformat()}

async def confirm(planner, task, state, now, *, writer_claim=None):
    draft = state.get("split_draft")
    operation_key = state.get("split_operation")
    if state["status"] not in {"no_slot", "proposed", "editing", "creating"} or not (draft or operation_key):
        return "分次安排已失效，請查看 /plan。"
    if not operation_key and (draft["expires_at"] <= now.isoformat()
                              or any(datetime.fromisoformat(s["start"]) <= now for s in draft["sessions"])):
        return "這份分次安排已過期。請重新安排。"
    db = planner.db
    claim = writer_claim or uuid4().hex
    lease = db.get_task_action_state("learning:tick") if writer_claim else db.mutate_task_action_state("learning:tick", lambda old: {
        "claim": claim, "until": (now + timedelta(minutes=10)).isoformat()}
        if not old or old["until"] <= now.isoformat() else old)
    if not lease or lease["claim"] != claim:
        return "排程正在處理，請稍後再點一次。"
    try:
        if not operation_key:
            slots = draft["sessions"]
            ranges = [tuple(datetime.fromisoformat(s[k]) for k in ("start", "end")) for s in slots]
            await planner.calendar.verify_owner()
            busy = [*await planner.calendar.busy(ranges[0][0], ranges[-1][1]), *reserved_windows(db)]
            reserved = reservations(planner, task["id"])
            if constraints(planner) != draft["constraints"]:
                return "空檔或排程限制已變更。請重新安排，再確認新的分次時段。"
            initial_budget = budgets_for(db, ranges[0][0], ranges[-1][1])
            budget = dict(initial_budget)
            for session, (begin, end) in zip(slots, ranges):
                minutes = session["minutes"]
                if find_slot(task, now, busy, reserved, planner.settings, minutes, budget,
                             draft["constraints"]["course_policy"], window=(begin, end),
                             align_minutes=False, lead_minutes=0 if draft.get("owner_placement") else 10) != (begin, end):
                    return "可安排的時間已變更。請重新安排，再確認新的分次時段。"
                day = begin.date().isoformat()
                budget[day] += minutes
            operation_key = "learning:split:" + draft["token"]

            def reserve():
                fresh = planner.get(task["id"])
                live = db.get_task(task["id"])
                if (fresh != state or not live or live["status"] != "open" or task_fields(live) != draft["snapshot"]
                        or budgets_for(db, ranges[0][0], ranges[-1][1]) != initial_budget):
                    return None
                creating = {**fresh, "status": "creating", "split_operation": operation_key}
                operation = {**draft, "status": "applying", "removed": [], "inserted": [], "deleted": [],
                             "exams": [], "factor": 1,
                             "snapshots": {str(task["id"]): {"task": draft["snapshot"], "state": creating}}}
                db._save_task_action_state(f"learning:task:{task['id']}", creating)
                db._save_task_action_state(operation_key, operation)
                return operation

            operation = db._run_task_action(reserve)
            if not operation:
                return "原任務或安排已更新。請使用最新卡片。"
        else:
            operation = db.get_task_action_state(operation_key)
        try:
            await execute(planner, operation, now, claim, time.monotonic() + 90, state_key=operation_key)
        except CalendarError:
            return "分次排程尚未完成。請回覆「繼續安排」或再按確認，已建立的時段會先核對。"
        missing = operation.get("unplanned_minutes", 0)
        summary = f"已安排 {sum(s['minutes'] for s in operation['sessions'])} 分鐘，剩下 {missing} 分鐘待排。" if missing else "已安排分次完成"
        return "\n".join([summary, task["title"], *block_lines(operation["sessions"])])
    finally:
        if writer_claim is None:
            db.mutate_task_action_state("learning:tick", lambda old: {**old, "until": now.isoformat()}
                                        if old and old.get("claim") == claim else old)
