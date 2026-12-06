"""Task-bound conversation over work-session proposals."""

from datetime import datetime, timedelta
import re
from uuid import uuid4

from .ai import AIError, ScheduleEditOutput
from .backward_planning import reserved_windows
from .learning_calendar import find_slot, is_completion_reply, overlaps, study_window
from .nightly_planning import deadline, day_bounds
from . import split_work
from .task_actions import task_fields
from .temporal_constraints import literal_weekday_conflict


def bind(planner, chat_id, message_id, context, now):
    planner.db.mutate_task_action_state(f"learning:dialogue:{chat_id}:{message_id}", lambda old: {
        **context, "expires_at": (now + timedelta(hours=2)).isoformat()
    })


def context_for(planner, chat_id, message_id, text, now):
    if message_id is not None:
        if planner.db.get_task_action_state(f"learning:edit-message:{chat_id}:{message_id}"):
            return None
        return (planner.db.get_task_action_state(f"learning:dialogue:{chat_id}:{message_id}")
                or planner.active_proposal_reply(message_id))
    pending = planner.db.get_task_action_state(f"learning:dialogue-pending:{chat_id}")
    if pending and pending["expires_at"] > now.isoformat():
        if re.fullmatch(r"(?:好[，, ]*)?(?:剩下的?.{0,12}(?:幫我找時間|另外安排)|分次完成|繼續安排|確認分次安排)[。！! ]*", text):
            return pending
        if (pending.get("alternative") or pending.get("first") or pending.get("split_offer")) and re.fullmatch(
                r"(?:好|可以|確認|就排這段|改排這段)[。！! ]*", text):
            return pending
        if (re.match(r"^(?:改成|改到|那就排|那改|換到)(?:今天|明天|後天|週|星期|下週|\d|上|下)", text)
                or re.match(r"^(?:不用|改成).{0,20}(?:分鐘|小時).{0,30}(?:排在|安排在|開始)", text)):
            return pending
        planner.db.mutate_task_action_state(f"learning:dialogue-pending:{chat_id}",
                                           lambda old: {} if old == pending else old)
    return None


def response(text, task, state, now, *, first=None, alternative=None, follow=False):
    context = {"task_id": task["id"], "token": state["token"],
               "expires_at": (now + timedelta(minutes=15)).isoformat()}
    if first:
        context["first"] = [value.isoformat() for value in first]
    if alternative:
        context["alternative"] = [value.isoformat() for value in alternative]
    if follow:
        context["follow"] = True
    return {"messages": [{"text": text, "learning_dialogue": context,
                          **({"requires_response": True} if first or alternative or follow else {})}]}


def time_range(value, tz):
    dates = tuple(datetime.fromisoformat(value[k]) for k in ("start", "end"))
    if any(d.utcoffset() is None for d in dates) or dates[0] >= dates[1]:
        raise ValueError("Invalid planning range")
    return tuple(d.astimezone(tz) for d in dates)


def search_range(planner, state, now):
    saved = state.get("availability_search") or state.get("requested_window")
    if saved:
        try:
            return time_range(saved, planner.settings.tz)
        except (KeyError, TypeError, ValueError):
            # A deadline may predate the last search. The live task still
            # supplies the binding deadline to every new availability check.
            pass
    return now, now + timedelta(days=7)


async def interpret(planner, task, state, instruction, now):
    text = instruction.strip().rstrip("。！! ")
    if re.fullmatch(r"(?:分次(?:完成|安排)?|拆成幾次|拆開安排)", text):
        return ScheduleEditOutput(actionable=True, operation="split", timing="keep",
                                  minutes=None, start=None, progress_note="")
    if re.fullmatch(r"(?:/cancel|取消|先不排|取消(?:這次)?安排|取消排程)", text):
        return ScheduleEditOutput(actionable=True, operation="cancel", timing="keep",
                                  minutes=None, start=None, progress_note="")
    if re.fullmatch(r"(?:重新安排|重排|再找時間)", text):
        return ScheduleEditOutput(actionable=True, timing="keep", minutes=None, start=None, progress_note="")
    if re.fullmatch(r"(?:優先安排|先排這個|把這項排在最前面)", text):
        return ScheduleEditOutput(actionable=True, operation="priority", timing="keep",
                                  minutes=None, start=None, progress_note="")
    if re.fullmatch(r"(?:降低優先順序|先排其他任務|把這項排到最後)", text):
        return ScheduleEditOutput(actionable=True, operation="lower_priority", timing="keep",
                                  minutes=None, start=None, progress_note="")
    dated_clock = re.fullmatch(r"(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2})\s+(\d{1,2}:\d{2})(?:\s+(\d{1,3})(?:\s*分鐘)?)?", text)
    if dated_clock:
        try:
            date = (datetime.fromisoformat(dated_clock[1]) if "-" in dated_clock[1] else
                    datetime.strptime(f"{now.year}/{dated_clock[1]}", "%Y/%m/%d"))
            hour, minute = map(int, dated_clock[2].split(":"))
            start = date.replace(hour=hour, minute=minute, tzinfo=now.tzinfo)
            return ScheduleEditOutput(actionable=True, timing="exact", start=start.isoformat(),
                minutes=int(dated_clock[3]) if dated_clock[3] else None, progress_note="")
        except ValueError:
            return None
    window = study_window(text, now, None)
    if window:
        begin, end, minutes = window
        return ScheduleEditOutput(actionable=True, timing="window", minutes=minutes,
                                  start=begin.isoformat(), window_end=end.isoformat(), progress_note="")
    if planner.ai is None:
        return None
    try:
        return await planner.ai.parse_schedule_edit(instruction, task, {**state, "card_dialogue": True}, now)
    except AIError:
        return None


class Availability:
    def __init__(self, planner, task, now, window, busy):
        self.task = task
        self.now = now
        self.cfg = planner.settings
        self.busy = busy
        self.reserved = split_work.reservations(planner, task["id"])
        self.protected = reserved_windows(planner.db)
        self.budget = split_work.budgets_for(planner.db, *window)
        self.policy = planner.db.get_task_action_state("learning:course-calendar-policy")

    @classmethod
    async def read(cls, planner, task, now, window):
        await planner.calendar.verify_owner()
        return cls(planner, task, now, window, await planner.calendar.busy(*window))

    def find(self, window, minutes, *, exact=False):
        return find_slot(self.task, self.now + timedelta(microseconds=1), [*self.busy, *self.protected], self.reserved,
                         self.cfg, minutes, self.budget, self.policy, window=window,
                         align_minutes=not exact, lead_minutes=0)

    def reasons(self, window, minutes):
        from .learning_calendar import class_windows, short_task_windows

        start, end = window
        classes = class_windows(start.date(), self.cfg.tz, self.policy)
        hours = day_bounds(start.date(), self.cfg)
        due = deadline(self.task, self.cfg)
        load = self.budget.get(start.date().isoformat(), 0) + sum(
            (b - a).total_seconds() / 60 for a, b in [*classes, *self.reserved]
            if a.date() == start.date()
        )
        collisions = [label(interval) for interval in self.busy if overlaps(start, end, [interval])]
        return [reason for blocked, reason in (
            (start <= self.now, "開始時間已過"),
            (due is not None and end > due, "會超過任務截止時間"),
            (start < hours[0] or end > hours[1], "超出設定的工作時間"),
            (collisions, "與 Calendar 既有行程重疊（" + "、".join(collisions[:2]) + "）"),
            (overlaps(start, end, [*classes, *short_task_windows(start.date(), self.cfg.tz, minutes)]),
             "與課程或保留的休息時段重疊"),
            (overlaps(start, end, [*self.protected, *self.reserved]), "與 Chronos 的保留時段重疊"),
            (load + minutes > self.cfg.learning_daily_minutes, "會超過當日工作量上限"),
        ) if blocked]

    def split(self, window, minutes, first=None, *, block_limit=180):
        busy = [*self.busy, *self.protected, *self.reserved]
        budget = self.budget.copy()
        for begin, end in self.reserved:
            day = begin.date().isoformat()
            budget[day] = budget.get(day, 0) + (end - begin).total_seconds() / 60
        if first:
            begin, end = first
            length = int((end - begin).total_seconds() / 60)
            if not split_work.MIN_BLOCK <= length <= block_limit or minutes - length < split_work.MIN_BLOCK:
                return [], minutes
            if self.find(first, length, exact=True) != first:
                return [], minutes
            day = begin.date().isoformat()
            budget[day] = budget.get(day, 0) + length
            later, missing = split_work.allocate(self.task, self.now, (end, window[1]), busy,
                self.cfg, minutes - length, budget, self.policy, block_limit=block_limit)
            return [(begin, end, length), *later], missing
        return split_work.allocate(self.task, self.now, window, busy, self.cfg, minutes, budget,
                                   self.policy, block_limit=block_limit)

    def search_reason(self, window, minutes):
        def fits(task, cfg, busy, reservations):
            return find_slot(task, self.now, busy, reservations, cfg, minutes, self.budget,
                             self.policy, window=window, lead_minutes=0)

        busy = [*self.busy, *self.protected]
        if fits(self.task, self.cfg, [], self.reserved):
            return "Calendar 行程或保留時段切開了可用時間"
        if fits(self.task, self.cfg.model_copy(update={"learning_daily_minutes": 1440}), busy, self.reserved):
            return "每日工作量上限不足以容納這段工作"
        if fits(self.task, self.cfg.model_copy(update={"learning_start_hour": 0, "learning_end_hour": 24}),
                busy, self.reserved):
            return "設定的工作時間內沒有足夠長的空檔"
        if deadline(self.task, self.cfg) and fits(
                {**self.task, "due_at": None, "timing": {}}, self.cfg, busy, self.reserved):
            return "截止時間前沒有足夠長的空檔"
        return f"符合行程、工作時間、期限與每日上限的可用時間不足 {minutes} 分鐘"


def label(window):
    begin, end = window
    return f"{begin:%m/%d %H:%M}–{end:%H:%M}" if begin.date() == end.date() else f"{begin:%m/%d %H:%M}–{end:%m/%d %H:%M}"


async def reply(planner, context, instruction, now, update_id):
    task_id, token = context["task_id"], context["token"]
    task, state = planner.db.get_task(task_id), planner.get(task_id)
    if not task or task["status"] != "open" or not state:
        return "這項任務目前已結束。"
    if context.get("expires_at", now.isoformat()) < now.isoformat() and planner.active_proposal_reply(
            state.get("message_id")) != {"task_id": task_id, "token": token}:
        return "這段排程對話已過期，請回覆最新的安排。"
    if state.get("dialogue_update") == update_id and state["status"] == "scheduled":
        return f"已安排「{task['title']}」｜{label(time_range(state, planner.settings.tz))}。"
    recovering = (state.get("dialogue_token") == token and state["status"] == "creating"
                  and (state.get("dialogue_update") == update_id or instruction.strip() in {"重試", "繼續安排"}))
    if state["token"] != token and not recovering:
        return "這份安排已更新，請回覆最新的安排。"
    if state.get("split_operation") and state["status"] == "creating":
        if instruction.strip() in {"重試", "繼續安排", "確認分次安排"}:
            return await split_work.confirm(planner, task, state, now)
        return "分次安排正在核對，回覆「繼續安排」可恢復原操作。"
    if state["status"] == "scheduled":
        if is_question(instruction):
            return f"目前已安排「{task['title']}」｜{label(time_range(state, planner.settings.tz))}。"
        from .agenda_context import operation
        from .gap_refill import keep_free
        intent = operation(instruction, planner.db.list_open_tasks(), [], now, task_id, None, None)
        bare = re.fullmatch(r'(?:/cancel|取消(?:這次)?安排|取消排程|取消)[，,。！! ].*|(?:/cancel|取消(?:這次)?安排|取消排程|取消)',
                            instruction)
        if bare or (intent and intent.action == 'plan_edit' and intent.task_ids == [task_id]):
            from .study_reschedule import cancel_booking
            return await cancel_booking(planner, task, state, now, keep_gap=keep_free(instruction))
        if intent and intent.action == 'task_complete' and intent.task_ids == [task_id]:
            from .task_completion import complete
            return complete(planner, task, intent.minutes, instruction)
        if intent and intent.task_ids != [task_id]:
            return '這則回覆與目前的行程項目不同，請另傳指令指定要操作的任務。'
        return await planner.revise(task_id, token, instruction, now, update_id=update_id)
    if not recovering and state["status"] not in {"proposed", "editing", "no_slot"}:
        return "這份安排已結束或正在核對，請查看 /plan。"
    if not recovering and task_fields(task) != state.get("snapshot"):
        return "任務內容已有變更，請從 /plan 重新安排。"
    if is_completion_reply(instruction):
        return planner.complete_unbooked(task, state, now)
    if not recovering and not state.get("minutes"):
        return response("這張舊卡片沒有保存排程時長。請從 /plan 重新開啟安排。", task, state, now)
    if not recovering:
        return await plan_reply(planner, task, state, context, instruction, now, update_id)
    return await place(planner, task, state, now, update_id)


def is_question(instruction):
    return bool(re.search(r"(?:為什麼|為何|怎麼沒|\bwhy\b)|^(?:請問|想問)|(?:可以嗎|能排嗎|可行嗎|[？?])\s*$",
                          instruction, re.I))


async def plan_reply(planner, task, state, context, instruction, now, update_id):
    question = is_question(instruction)
    yes = bool(re.fullmatch(r"(?:好|可以|確認|就排這段|改排這段)[。！! ]*", instruction))
    if context.get("alternative") and yes:
        chosen = time_range(dict(zip(("start", "end"), context["alternative"])), planner.settings.tz)
        if chosen[0] <= now:
            return response("這段時間已過，請指定其他時間。", task, state, now)
        availability = await Availability.read(planner, task, now, chosen)
        length = int((chosen[1] - chosen[0]).total_seconds() / 60)
        if availability.find(chosen, length, exact=True) != chosen:
            return response("這段時間剛有變動，請指定其他時間。", task, state, now)
        return await place(planner, task, state, now, update_id, chosen)
    accept_split = bool((context.get("first") or context.get("split_offer")) and re.fullmatch(
        r"(?:好(?:[，, ]*剩下的?.{0,12}(?:幫我找時間|另外安排))?|可以|確認|剩下的?.{0,12}(?:幫我找時間|另外安排))[。！! ]*",
        instruction))
    if state.get("split_draft") and not question and re.fullmatch(r"(?:好|可以|確認|確認分次安排|繼續安排)[。！! ]*", instruction):
        return await split_work.confirm(planner, task, state, now)
    conflict = literal_weekday_conflict(instruction, now)
    if conflict:
        return conflict
    edit = None if accept_split else await interpret(planner, task, state, instruction, now)
    if (not edit or not edit.actionable) and not accept_split and not question:
        return response("你想調整日期、時長，還是分次安排？可以直接告訴我。", task, state, now)
    operation = "explain" if question else "split" if accept_split else edit.operation
    if operation == "cancel":
        await planner.callback("postpone", task["id"], state["token"], state.get("message_id"))
        if (planner.get(task["id"]) or {}).get("status") == "postponed":
            return f"已取消「{task['title']}」這次安排，任務仍待完成。"
        return "安排剛有變更，請查看 /plan。"
    if operation in {"priority", "lower_priority"}:
        return prioritize(planner, task, state, lower=operation == "lower_priority")
    tz = planner.settings.tz
    horizon = now + timedelta(days=7)
    original_start, original_end = search_range(planner, state, now)
    minutes = state["minutes"] if operation in {"split", "explain"} or edit.minutes is None else edit.minutes
    exact = bool(edit and edit.actionable and edit.timing == "exact")
    selected = None
    try:
        if accept_split and context.get("first"):
            selected = time_range(dict(zip(("start", "end"), context["first"])), tz)
        elif edit and edit.actionable and edit.timing in {"exact", "window"}:
            start = datetime.fromisoformat(edit.start)
            if start.utcoffset() is None or (exact and (start.second or start.microsecond)):
                raise ValueError
            end = start + timedelta(minutes=minutes) if exact else datetime.fromisoformat(edit.window_end)
            selected = time_range({"start": start.isoformat(), "end": end.isoformat()}, tz)
    except (ValueError, TypeError, OverflowError):
        return response("請補上有效的日期與時段。", task, state, now)
    begin, end = selected or (original_start, original_end)
    if edit and edit.timing == "soon" and operation == "adjust":
        begin, end = now, horizon
    if (operation == "adjust" and not selected and edit.timing == "keep" and edit.minutes is not None
            and state.get("start") and state["status"] != "no_slot"):
        begin = datetime.fromisoformat(state["start"]).astimezone(tz)
        end, exact = begin + timedelta(minutes=minutes), True
    if end <= now or begin >= horizon or (selected and end > horizon):
        return response("請指定未來七天內的時段。", task, state, now)
    original_end = min(original_end, horizon)
    search_end = min(end, horizon)
    alternative_end = max(search_end, min(day_bounds(begin.date(), planner.settings)[1], horizon)
                          if selected else search_end)
    if operation in {"explain", "split"} and selected:
        alternative_end = max(alternative_end, original_end)
    read_window = (max(now, begin), alternative_end)
    availability = await Availability.read(planner, task, now, read_window)
    window = (begin, search_end)
    slot = availability.find(window, minutes, exact=exact)
    if exact and slot != window:
        slot = None
    if operation == "adjust" and slot:
        return await place(planner, task, state, now, update_id, slot,
                           owner_estimate=edit.minutes)
    if operation == "split":
        first = selected if selected and selected[1] - selected[0] < timedelta(minutes=minutes) else None
        split_end = max(search_end, original_end) if first else search_end
        blocks, missing = availability.split((max(now, begin), split_end), minutes, first=first,
                                             block_limit=(edit.block_minutes if edit else None) or 180)
        if len(blocks) == 1 and not missing:
            return await place(planner, task, state, now, update_id, blocks[0][:2])
        if not blocks or missing:
            detail = f"目前只找到 {minutes - missing}／{minutes} 分鐘。要擴大日期範圍嗎？"
            return response(detail, task, state, now)
        draft = await split_work.preview(planner, task, state, now, placement=(blocks, missing))
        current = planner.get(task["id"])
        if not isinstance(draft, dict) or current["token"] == state["token"]:
            return draft
        confirmation = await split_work.confirm(planner, task, current, now)
        return response(confirmation, task, planner.get(task["id"]), now, follow=True)
    if slot:
        return response(f"目前查到 {label(slot)} 可安排 {minutes} 分鐘。要改排到這段嗎？",
                        task, state, now, alternative=slot)
    duration = int((search_end - begin).total_seconds() / 60)
    short = selected and 0 < duration < minutes
    reasons = availability.reasons(window, min(minutes, duration)) if selected or exact else []
    if short and not reasons and availability.find(window, duration, exact=True) == window:
        first = window
        blocks, missing = availability.split((begin, max(search_end, original_end)), minutes, first=first)
        detail = f"{label(window)} 目前有空，但只有 {duration} 分鐘，任務預計需要 {minutes} 分鐘。"
        if blocks and not missing:
            return response(detail + f"可以先做這段，其餘 {minutes - duration} 分鐘另排。要分次安排嗎？",
                            task, state, now, first=first)
        return response(detail + "目前沒找到能補足剩餘時間的空檔。你想擴大日期範圍嗎？",
                        task, state, now, follow=True)
    alternative = (availability.find((max(now, search_end if exact or reasons else begin), alternative_end), minutes)
                   if alternative_end > max(now, search_end) else None)
    missing = minutes
    if not alternative:
        _, missing = availability.split(window, minutes)
    reason = "、".join(reasons) if reasons else (
        f"只涵蓋 {duration} 分鐘，任務需要 {minutes} 分鐘" if short else
        f"可用的空檔分散，沒有連續 {minutes} 分鐘" if not alternative and not missing else
        availability.search_reason(window, minutes))
    suggestion = (f"目前 {label(alternative)} 有空，要改排到這段嗎？" if alternative else
                  "可以保留總時長分次完成。要分次安排嗎？" if not missing else
                  "你可以指定其他日期或調整預估時長。")
    result = response(f"{label(window)} 無法安排「{task['title']}」：{reason}。{suggestion}", task, state, now,
                      alternative=alternative, follow=not alternative)
    if not alternative and not missing:
        result["messages"][0]["learning_dialogue"]["split_offer"] = True
    return result


def prioritize(planner, task, state, *, lower):
    def save():
        queue = planner.db.get_task_action_state("learning:proposal-queue") or {}
        if planner.get(task["id"]) != state or queue.get("active_task_id") != task["id"]:
            return "排程順序已變更，請從最新卡片確認。"
        task_id = task["id"]
        ids = [i for i in queue.get("requested_task_ids", []) if i != task_id]
        replacement = {**queue, "requested_task_ids": [task_id, *ids]}
        if lower:
            open_ids = {item["id"] for item in planner.db.list_open_tasks()}
            candidates = [i for i in ids if i in open_ids and
                          (planner.get(i) or {}).get("status") in {"queued", "planning", "proposed", "editing", "no_slot"}]
            if not candidates:
                return "目前排程佇列沒有其他待處理的任務。"
            retired = [state[key] for key in ("message_id", "edit_message_id") if state.get(key)]
            queued = {key: value for key, value in state.items() if key not in {
                "message_id", "edit_message_id", "start", "end", "split_draft"}}
            planner.db._save_task_action_state(f"learning:task:{task_id}", {
                **queued, "token": uuid4().hex, "status": "queued", "requested_minutes": state["minutes"]
            })
            replacement.update(active_task_id=candidates[0], requested_task_ids=[*candidates, task_id],
                               retire_message_ids=list(dict.fromkeys([*queue.get("retire_message_ids", []), *retired])))
        planner.db._save_task_action_state("learning:proposal-queue", replacement)
        return (f"「{task['title']}」已移到待排任務之後。" if lower else
                f"「{task['title']}」已列為目前優先處理的排程。")
    return planner.db._run_task_action(save)


async def place(planner, task, state, now, update_id, slot=None, owner_estimate=None):
    claim = uuid4().hex
    lease = planner.db.mutate_task_action_state("learning:tick", lambda old: {
        "claim": claim, "until": (now + timedelta(minutes=10)).isoformat()
    } if not old or old["until"] <= now.isoformat() else old)
    if lease["claim"] != claim:
        return "另一項排程正在處理，請稍後再試。"
    try:
        if planner.get(task["id"]) != state:
            return "這份安排剛有變更，請查看最新排程。"
        if slot is None:
            result = await planner.book(task, state, now)
        else:
            start, end = slot
            duration = int((end - start).total_seconds() / 60)
            result = await planner._revise(task["id"], state["token"], f"{start:%Y-%m-%d %H:%M} {duration}",
                now, dialogue_update=update_id, owner_estimate=owner_estimate)
        current = planner.get(task["id"])
        if current["status"] == "scheduled":
            result = f"已安排「{task['title']}」｜{label(time_range(current, planner.settings.tz))}（{current['minutes']} 分鐘）。"
        return response(result, task, current, now)
    finally:
        planner.db.mutate_task_action_state("learning:tick", lambda old:
            {**old, "until": now.isoformat()} if old and old.get("claim") == claim else old)
