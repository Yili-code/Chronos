"""Validated natural-language routing; models choose data, never executable commands."""
from datetime import date, datetime, timedelta
from html import escape
import re
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from .ai import AIError
from .google_calendar import CalendarError
from .gmail import GmailError
from .task_actions import task_fields


class Intent(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    action: Literal[
        "task_create", "task_edit", "task_complete", "task_list", "task_review", "undo", "clear_tasks", "event_create",
        "plan_list", "plan_request", "task_schedule", "plan_edit", "plan_feedback", "backward", "backward_progress",
        "event_reset", "study_reset", "sequence_replan", "study_replan", "replan", "agenda", "free", "info", "reminder_create", "reminder_list", "reminder_cancel",
        "classday", "calendar_view", "calendar_edit", "ai_usage", "announcements", "announcement",
        "mail_next", "cancel", "clarify", "unsupported", "acknowledge", "preference", "assignment_query", "assignment_scan",
        "briefing", "weekly", "time_usage",
    ]
    task_ids: list[Annotated[int, Field(strict=True, ge=1)]] = Field(default_factory=list, max_length=100)
    target_selection: Literal["single", "all", "ambiguous"] = "single"
    instruction: str = Field(default="", max_length=4000)
    question: str | None = Field(default=None, max_length=250)
    start: datetime | None = None
    end: datetime | None = None
    agenda_keywords: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(default_factory=list, max_length=6)
    reference: str | None = Field(default=None, max_length=64, pattern=r"^[a-f0-9]+$")
    page: int = Field(default=1, ge=1, le=999999)
    minutes: int | None = Field(default=None, ge=1, le=1440)
    outcome: Literal["done", "partial", "skipped"] | None = None
    operation: Literal["enable", "disable", "reset", "term"] | None = None
    day: date | None = None
    end_day: date | None = None
    title: str | None = Field(default=None, min_length=1, max_length=150)
    content: str | None = Field(default=None, max_length=2000)
    event_category: Literal["exam", "contest", "meeting", "social", "other"] | None = None
    reset_type: str | None = Field(default=None,min_length=1,max_length=40)
    edit_field: Literal["title", "content"] | None = None
    preference_operation: Literal["set", "list", "forget"] | None = None
    preference_key: str | None = Field(default=None, min_length=1, max_length=80)
    preference_value: str | None = Field(default=None, min_length=1, max_length=300)
    assignment_course: Literal['security', 'computer-architecture', 'software-engineering', 'graph-algorithms',
                              'database-systems', 'competitive-programming', 'operating-systems'] | None = None


TARGET_ACTIONS = {"task_edit", "task_complete", "plan_request", "task_schedule", "plan_edit", "plan_feedback"}


def explicit_plan_batch(text, items, ids):
    """Require owner evidence before expanding a model match to multiple targets."""
    if re.search(r"或者|還是|还是|或|\bor\b", text, re.I):
        return False
    reference = r"#?\d+(?!\d)(?!\s*(?:minutes?\b|mins?\b|hours?\b|hrs?\b|小時|小时|分鐘|分钟))"
    enumeration = re.search(rf"(?<![a-z])tasks?\s*{reference}(?:\s*(?:[,，、/&+]|\band\b|和|與|及)\s*(?:tasks?\s*)?{reference})+", text, re.I)
    if enumeration:
        resolved = []
        for fixed, number in re.findall(r"(#?)(\d+)", enumeration[0]):
            position = int(number)
            if fixed:
                resolved.append(position)
            elif 1 <= position <= len(items):
                resolved.append(items[position - 1]['id'])
            else:
                return False
        return list(dict.fromkeys(resolved)) == ids
    if re.search(r"全部|所有|都要|都排|這幾[項個筆]|这几[项个笔]|\ball\b|\bthese\s+tasks\b", text, re.I):
        return True
    count = re.search(r"[這这](\d+|兩|两|二|三|四|五|六|七|八|九|十)[項项個个筆笔]", text)
    if count:
        numbers = {'兩': 2, '两': 2, '二': 2, '三': 3, '四': 4, '五': 5,
                   '六': 6, '七': 7, '八': 8, '九': 9, '十': 10}
        return (int(count[1]) if count[1].isdigit() else numbers[count[1]]) == len(ids)
    by_id = {item['id']: item for item in items}
    return bool(re.search(r"和|與|及|、|\band\b", text, re.I)) and all(
        by_id[i]['title'].casefold() in text.casefold() for i in ids)


def explicit_event_minutes(text):
    """Preserve explicit numeric duration even if the classifier omits it."""
    matches = re.findall(r"(?<![\d:])(\d+(?:\.\d+)?)\s*(hours?|hrs?|h\b|小時|小时|minutes?|mins?|min\b|分鐘|分钟)", text, re.I)
    if not matches:
        return None
    total = sum(float(value) * (60 if unit.lower().startswith('h') or unit in {'小時', '小时'} else 1)
                for value, unit in matches)
    return total if total == int(total) else -1


MEETING_TOPIC_REQUEST = re.compile(
    r"^\s*(?:(?:請|请|幫我|帮我)\s*)*(?:重排|重新(?:規劃|规划|安排|擬定|拟定))"
    r"[^\n。！？]{0,80}?(?:meeting|會議|会议)\s*(?:的\s*)?(?:主題|主题|議程|议程)"
    r"\s*[。.!！?？]?\s*$",
    re.I,
)
MEETING_TOPIC_QUESTION = "你想擬定會議議程，還是修改行事曆上的會議標題？請告訴我要處理哪幾場會議，以及想討論的方向。"


async def prepare(app, text, *, update_id=None, chat_id=None, bound_task_id=None, agenda_context=None, request_date=None):
    """Run external interpretation before the caller's task/receipt transaction."""
    now = datetime.now(app.settings.tz)
    key = f"intent:clarify:{chat_id}"
    persistent = chat_id is not None and update_id is not None
    from . import replan_time
    from . import task_focus
    from .priority_reflow import named_request, requests_moves
    if (persistent and app.settings.enable_learning_calendar and requests_moves(text)
            and not task_focus.window(text, now)):
        if request_date is not None and request_date < now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp():
            return lambda: '請重新送出指示，並確認要保留的日期與時間。'
        try:
            result = await named_request(app.learning_calendar(), chat_id, text, update_id, now,
                                         bound_task_id=bound_task_id)
        except (AIError, CalendarError):
            result = '目前無法核對指定時段。請稍後重試或查看原安排。'
        return lambda: result
    if replan_time.SORT.fullmatch(replan_time.compact(text)):
        return lambda: app.message_bundle(
            {"text": app.task_list_text(), "parse_mode": "HTML"})
    reflow = replan_time.request(text, now)
    if reflow or app.calendar_replan.clears_all_day_tomorrow(text):
        if not persistent or not app.settings.enable_learning_calendar:
            return lambda: "請在已啟用排程的 Telegram 對話操作。"
        if request_date is not None and request_date < now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp():
            return lambda: "這則訊息是在前一天送出的。請重新指定要空出的日期。"
        try:
            preview = await app.calendar_replan.preview(app.learning_calendar(), chat_id, text, update_id, now=now, task_reflow=reflow)
        except CalendarError as error:
            preview = f"Calendar 讀取失敗，未修改行程。{error}"
        return lambda: preview
    pending = app.db.get_task_action_state(key) if persistent else None
    if pending and pending.get("expires_at", "") <= now.isoformat():
        pending = None
    if agenda_context is not None and pending and pending.get('agenda_context') != agenda_context:
        pending = None
    if pending and re.fullmatch(r"\s*(?:看不懂(?:你的意思)?|不懂|什麼意思|什么意思|what do you mean)[？?。!！]*\s*", text, re.I):
        original = escape(pending['instruction'])
        question = escape(pending['question'])
        example = '\n例如「明天處理」或「星期五前完成」，分別表示工作日期與完成期限。' if re.search(r'時間|何時|哪天|日期|期限', pending['question']) else ''
        return lambda: app.message_bundle({'text': f'剛才是在確認「{original}」。\n{question}{example}\n直接回覆這個問題即可，不必重述整件事。', 'parse_mode': 'HTML'})
    recent = app.db.get_task_action_state(f'intent:recent:{chat_id}') if persistent else None
    if recent and recent.get('expires_at', '') <= now.isoformat():
        recent = None
    from . import task_completion
    completion_pending = app.db.get_task_action_state(f'completion:recent:{chat_id}') if persistent and app.settings.enable_learning_calendar else None
    if (completion_pending and not pending and recent
            and recent.get('action') in {'task_complete', 'plan_feedback'}
            and recent.get('task_ids') == [completion_pending['task_id']]):
        completion_reply = task_completion.followup(app.learning_calendar(), text, chat_id, now, completion_pending)
        if completion_reply is not None:
            return completion_reply
    items = app.tasks.list_open()
    by_id = {item["id"]: item for item in items}
    from . import agenda_context as agendas
    if persistent and agenda_context is None:
        entries = agendas.recent_entries(app.db, chat_id, now)
    else:
        entries = (agenda_context or {}).get('entries', [])
    if bound_task_id is not None and bound_task_id not in by_id:
        return lambda: "這項任務已結束，請從 /task 選擇其他任務。"
    if (reply := agendas.completed_reply(app.db, text, entries, items, now)):
        return lambda: app.message_bundle({"text": reply, "parse_mode": "HTML"})
    from . import preferences
    saved_preferences = preferences.read(app.db, chat_id) if persistent else {}
    context = {"bound_task_id": bound_task_id, "clarification": pending,
               "preferences": saved_preferences, "recent_request": recent}
    from . import study_revision
    recent_plan = study_revision.recent_context(app.db, now) if persistent else None
    if recent_plan:
        context['recent_study_agenda'] = recent_plan
    if agenda_context is not None:
        context['today_agenda'] = agenda_context
    elif entries:
        context['recent_agenda'] = {'date': now.date().isoformat(), 'entries': [
            {k: entry.get(k) for k in ('title', 'start', 'end', 'task_id')} for entry in entries[:60]
        ]}
    interpret_items = [
        {"id": item["id"], "position": position, **task_fields(item)}
        for position, item in enumerate(items, 1)
    ]
    if agenda_context is not None:
        interpret_items = [{"id": entry['task_id'], "position": position, **task_fields(by_id[entry['task_id']])}
                           for position, entry in enumerate(agenda_context['entries'], 1)
                           if entry.get('task_id') in by_id]
    from . import sequence_replan, study_reset, event_reset
    reset_pending = app.db.get_task_action_state(study_reset.KEY) if persistent else None
    if (persistent and app.settings.enable_learning_calendar and
            (study_reset.looks_reset(text) or study_reset.pending_reply(reset_pending, text))):
        if request_date is not None and now.timestamp()-request_date>600:
            from .reset_conversation import EXPIRED
            return lambda:EXPIRED
        try:
            handler = event_reset.resume if study_reset.pending_reply(reset_pending,text) else study_reset.run
            result = await handler(app.learning_calendar(), chat_id, text, update_id, now)
        except (AIError, CalendarError, ValueError) as error:
            result = 'Study rebuild paused.\n' + escape(str(error))
        return lambda: result
    if reset_pending and reset_pending.get('status') == 'question':
        context['study_reset_question'] = {k: reset_pending.get(k) for k in ('instruction', 'question')}
        context['event_reset_type'] = reset_pending.get('event_type','study')
    ordered_pending = app.db.get_task_action_state(app.calendar_replan.key(chat_id)) if persistent else None
    if sequence_replan.has_clarification(ordered_pending):
        context['ordered_sequence_question'] = {k:ordered_pending.get(k) for k in ('parsed','question','candidates')}
    else:
        ordered_pending = None
    if persistent and app.settings.enable_learning_calendar and (sequence_replan.looks_ordered(text) or (ordered_pending and sequence_replan.looks_choice_answer(text))):
        try:
            result = await sequence_replan.preview(app.learning_calendar(), chat_id, text, update_id, now=now)
        except (AIError, CalendarError, ValueError) as error:
            result = 'Ordered rescheduling could not be prepared. Nothing changed.\n' + escape(str(error))
        return lambda: result
    reminder_items = list((app.db.get_task_action_state(app.reminders.KEY) or {}).values()) if persistent else []
    reminder_items = [item for item in reminder_items if item.get("chat_id") == chat_id
                      and item.get("status") in {"active", "pending"}]
    bulletins = app.db.list_announcements() if persistent else []
    from . import task_references
    focus_request = task_focus.request(text, now)
    focus_target = None
    if focus_request:
        ref = focus_request["reference"]
        focus_target = by_id.get(ref) if focus_request["stable_id"] else next((by_id[item["id"]] for item in interpret_items if item["position"] == ref), None)
        if not focus_target:
            return lambda: "找不到指定的未完成任務，請用 /task 確認編號。沒有調整行程。"
        if bound_task_id is not None and focus_target["id"] != bound_task_id:
            return lambda: "回覆的任務與指定目標不同，請重新選擇任務。沒有調整行程。"
    elif scope:=task_focus.window(text,now):
        named=task_focus.named_target(text,items)
        if named is not None:
            focus_target=by_id[named]
            focus_request=scope
            if bound_task_id is not None and named!=bound_task_id:
                return lambda:'回覆的任務與指定目標不同，請重新選擇任務。沒有調整行程。'
    try:
        literal_completed=task_references.explicit_completion(text,interpret_items)
        matched_completed = task_completion.chapter_matches(text, items) if task_completion.explicit_done(text) else []
        if MEETING_TOPIC_REQUEST.fullmatch(text):
            intent = Intent(action="clarify", question=MEETING_TOPIC_QUESTION, instruction=text)
        elif focus_request:
            intent = Intent(action="replan", task_ids=[focus_target["id"]], instruction=text)
        elif literal_completed is not None:
            intent=Intent(action='task_complete' if literal_completed else 'clarify',task_ids=literal_completed,
                question=None if literal_completed else '請用 /task 確認要完成的任務編號。',instruction=text)
        elif (contextual := agendas.operation(text, items, entries, now, bound_task_id if agenda_context else None, recent, pending)):
            intent = contextual
        elif matched_completed:
            intent = Intent(action='task_complete', task_ids=matched_completed,
                target_selection='single' if len(matched_completed) == 1 else 'ambiguous', instruction=text,
                minutes=task_completion.reported_minutes(text))
        else:
            intent = await app.ai.classify_intent(text, interpret_items, now, context=context,
            reminders=[{k: item.get(k) for k in ("token", "title", "start")} for item in reminder_items],
            announcements=[{"id": token, "title": record["announcement"]["title"]}
                           for token, record in bulletins])
        # Also validate tool substitutes and malformed provider return values.
        intent = Intent.model_validate(intent)
    except AIError as error:
        return lambda reply=str(error): "目前無法理解這個要求，沒有變更任何內容。\n" + escape(reply)
    except ValueError:
        return lambda: app.message_bundle({
            "text": "我沒有判斷出你想做的操作。你想查詢、修改，還是新增？請告訴我對象和想要的結果。",
            "requires_response": True,
        })

    if intent.action == 'task_review':
        from . import task_review
        if not task_review.wording_request(text):
            if not pending and bound_task_id is None and task_review.standalone_work(text):
                intent = Intent(action='task_create', instruction=text)
            else:
                intent = Intent(action='clarify', instruction=text,
                    question='你想新增工作，還是調整現有任務的標題或標籤？')

    focus_scope = task_focus.window(text, now)
    if not focus_request and focus_scope and intent.action in {
            'replan', 'plan_request', 'plan_edit', 'task_schedule', 'task_complete', 'task_create'}:
        if len(intent.task_ids) != 1 or intent.task_ids[0] not in by_id:
            intent = Intent(action='clarify', question='下午要保留給哪一項未完成任務？', instruction=text)
        else:
            focus_target = by_id[intent.task_ids[0]]
            focus_request = focus_scope
            intent = Intent(action='replan', task_ids=[focus_target['id']], instruction=text)
    if (intent.action in {'plan_request','plan_edit'} and len(intent.task_ids)>1
            and study_revision.is_correction(text)):
        intent.action='study_replan'

    # A date-only answer to the just-created task cannot create a duplicate,
    # even if the classifier chooses task_create. Explicit new work stays model-routed.
    date_answer = re.fullmatch(r"\s*(明後天|明天或後天|明天|後天)(?:[，,\s]*(?:因為|因为|要等|等)[^。！？\n]{1,200})?[。.!！]?\s*", text)
    recent_ids = (recent or {}).get('task_ids', [])
    if (date_answer and not pending and recent and recent.get('action') == 'task_create'
            and len(recent_ids) == 1 and recent_ids[0] in by_id
            and bound_task_id in {None, recent_ids[0]}
            and not re.search(r'新增|新建|刪除|删除|完成|改成|改為|改为', text)):
        offset = 2 if date_answer[1] == '後天' else 1
        begin = (now + timedelta(days=offset)).replace(hour=0, minute=0, second=0, microsecond=0)
        stop = begin + timedelta(days=2 if date_answer[1] in {'明後天', '明天或後天'} else 1)
        intent = Intent(action='plan_request', task_ids=recent_ids, start=begin, end=stop,
            instruction=recent['instruction'] + '\n' + text)

    if pending and len(pending.get('candidate_ids', [])) == 1:
        previous_intent = pending.get('parsed_intent') or {}
        completed_before = previous_intent.get('outcome') == 'done' or task_completion.explicit_done(pending['instruction'])
        answer_minutes = task_completion.duration_answer(text)
        if completed_before and (answer_minutes is not None or task_completion.explicit_done(text)):
            intent = Intent(action='plan_feedback', task_ids=pending['candidate_ids'], outcome='done',
                minutes=answer_minutes, instruction=pending['instruction'] + '\n' + text)

    if agenda_context is not None:
        from . import agenda_context as agendas
        if not agendas.current(app.db, agenda_context):
            return lambda: agendas.STALE

    if intent.action == "acknowledge" and not intent.question:
        return lambda: "收到"

    instruction = intent.instruction or text
    if intent.action in {'study_reset','event_reset'} and request_date is not None and now.timestamp()-request_date>600:
        from .reset_conversation import EXPIRED
        return lambda:EXPIRED
    # Keep the owner's field choice across a clarification, outside model discretion.
    from . import edit_fields
    title_choice=edit_fields.title_change(text)
    content_choice=edit_fields.content_change(text)
    field_answer = bool(re.fullmatch(r"\s*(?:(?:修改|更改|改|更新)(?:他|它|這個任務|这个任务)?的?(?:內容|内容)|(?:edit|change|update)\s+(?:the\s+)?content)[。.!！]?\s*", text, re.I))
    if field_answer and pending and len(pending.get("candidate_ids", [])) == 1:
        intent.action = "task_edit"
        intent.task_ids = pending["candidate_ids"]
        intent.question = None
        intent.edit_field = "content"
        instruction = pending["instruction"] + "\nOnly change content; preserve title."
    elif intent.action=='task_edit' and title_choice and not content_choice:
        intent.edit_field='title'
    elif intent.action == "task_edit" and not title_choice and (content_choice or intent.edit_field == "content"
            or re.search(r"剩下|還剩|还剩|\bremaining\b", text, re.I)
            or (pending and pending.get("edit_field") == "content" and intent.task_ids == pending.get("candidate_ids"))):
        intent.edit_field = "content"
        instruction += "\nOnly change content; preserve title."
    ids = list(dict.fromkeys(intent.task_ids))
    from . import task_references
    if intent.action in TARGET_ACTIONS:
        if task_references.nonoperative(text):
            return lambda: '這是引用或假設內容，沒有變更任務。'
        if intent.action=='task_complete' and task_references.completion_blocked(text):
            return lambda: '任務維持未完成，沒有標記完成。'
        literal_ids=task_references.literal_ids(text,interpret_items)
        if literal_ids is not None:
            if not literal_ids:
                return lambda: '要操作哪一項任務？請用 /task 確認編號。沒有變更。'
            ids=literal_ids
            intent.task_ids=ids
    # A matched existing task with a requested start is scheduling, never creation.
    if ids and intent.start is not None and intent.end is None and intent.action in {'task_create', 'plan_request'}:
        intent.action = 'task_schedule'
    elif ids and intent.action == 'task_create' and intent.start is not None and intent.end is not None:
        intent.action = 'plan_request'
    elif ids and intent.action == 'task_create':
        intent.action = 'clarify'
        intent.question = '這項任務已存在。要安排它的工作時段，還是另建不同的任務？'
    if agenda_context is not None and any(i not in {entry.get('task_id') for entry in agenda_context['entries']} for i in ids):
        return lambda: '指定項目不在這份行程中，請重新指定名稱。沒有變更。'
    if bound_task_id is not None and intent.action in TARGET_ACTIONS:
        if ids and ids != [bound_task_id]:
            return lambda: "回覆的任務與指定目標不同，請重新選擇任務。沒有變更。"
        ids = [bound_task_id]

    def clarify(question, candidates=None):
        candidates = (candidates or [])[:8]
        lines = [escape(question)] + ([f"{n}. {escape(task_completion.display_title(by_id[i]['title'])[:160])}"
                              for n, i in enumerate(candidates, 1) if i in by_id] if len(candidates) > 1 else [])
        state = {"instruction": instruction, "question": question,
                 "parsed_intent": intent.model_dump(mode="json"), "action": intent.action, "edit_field": intent.edit_field, "candidate_ids": candidates,
                 "snapshots": {str(i): task_fields(by_id[i]) for i in candidates if i in by_id},
                 "expires_at": (now + timedelta(minutes=10)).isoformat(), "token": uuid4().hex}
        if agenda_context is not None:
            state['agenda_context'] = agenda_context
        def save():
            if persistent:
                app.db.mutate_task_action_state(key, lambda old: state)
            return app.message_bundle({"text": "\n".join(lines), "parse_mode": "HTML", "requires_response": True})
        return save

    if intent.action == 'task_schedule' and intent.start is not None and intent.end is not None:
        intent.action = 'plan_request'
    scheduling_window = None
    if intent.action in {'plan_request', 'task_create'} and (intent.start is not None or intent.end is not None):
        if (intent.start is None or intent.end is None or intent.start.utcoffset() is None or
                intent.end.utcoffset() is None or not intent.start < intent.end or
                not now < intent.end <= now + timedelta(days=7)):
            return clarify('想在哪幾天安排這項工作？請提供未來七天內的日期範圍。', ids)
        if intent.minutes is not None and not 15 <= intent.minutes <= 180:
            return clarify('每項工作時段需為 15 至 180 分鐘，請調整時長。', ids)
        scheduling_window = (intent.start, intent.end)
        if not persistent or not app.settings.enable_learning_calendar:
            return clarify('目前未啟用排程。要先保存為未排程的待辦嗎？', ids)
    if any(i not in by_id for i in ids):
        return clarify("找不到指定的未完成任務，請重新指定名稱。")
    batch_plan = (intent.action == "plan_request" and intent.target_selection == "all"
                  and 1 <= len(ids) <= 20 and explicit_plan_batch(text, items, ids))
    if intent.action in TARGET_ACTIONS and (intent.target_selection == "ambiguous" or (len(ids) != 1 and not batch_plan)):
        return clarify("要操作哪一項任務？", ids or [item['id'] for item in interpret_items])
    if intent.action == "clarify" or intent.question:
        return clarify(intent.question or "請補充要處理的事項。", ids)
    if intent.action == "unsupported":
        return lambda: "目前無法處理這個要求。可以查行程、新增或調整任務。"
    if intent.action == "preference":
        if not persistent:
            return lambda: "請在 Telegram 對話管理偏好。"
        operation = intent.preference_operation
        if operation not in {"set", "list", "forget"}:
            return clarify("想記住、查詢，還是忘記哪一項偏好？")
        if operation != "list" and not intent.preference_key:
            return clarify("請說明是哪一項偏好。")
        if operation == "set" and not intent.preference_value:
            return clarify("請說明偏好的內容。")
        return lambda: preferences.apply(app.db, chat_id, operation,
                                        intent.preference_key, intent.preference_value)
    if ids and pending:
        for task_id in ids:
            snapshot = pending.get("snapshots", {}).get(str(task_id))
            if snapshot is not None and task_fields(by_id[task_id]) != snapshot:
                return clarify("這項任務剛有變更，請重新說明要做的操作。", [task_id])

    task_id = ids[0] if len(ids) == 1 else None
    selected = by_id.get(task_id)
    if selected and intent.action=='task_edit' and edit_fields.open_status_request(text):
        return lambda: f'「{escape(selected["title"])}」目前就是未完成，不需要另建任務。內容與行程維持原樣。'
    # Fixed commands below are internal adapters to existing validated handlers.
    # Neither the model nor the user can supply a command name here.
    simple = {"task_list": "/task", "task_review": "/reviewtasks", "undo": "/undo", "clear_tasks": "/clear",
              "plan_list": "/plan", "free": "/free", "info": "/info",
              "calendar_view": "/calendar", "ai_usage": "/ai_usage",
              "briefing": "/brief", "weekly": "/week", "time_usage": "/time"}
    try:
        if intent.action == 'assignment_query':
            from . import assignment_access
            action = lambda: assignment_access.query(app.db, app.settings, course=intent.assignment_course, page=intent.page)
        elif intent.action == 'assignment_scan':
            from . import assignment_access
            if intent.assignment_course is not None:
                return lambda: assignment_access.query(app.db, app.settings, course=intent.assignment_course, page=intent.page)
            action = lambda: assignment_access.request_refresh(app.db, app.settings, chat_id, update_id)
        elif intent.action=='free' and (intent.start is not None or intent.end is not None):
            if (intent.start is None or intent.end is None or intent.start.utcoffset() is None
                    or intent.end.utcoffset() is None or not timedelta(0)<intent.end-intent.start<=timedelta(days=7)
                    or intent.end>now+timedelta(days=7)):
                return clarify('想查哪一天、哪個時段的空檔？請提供未來七天內的範圍。')
            from .free_time import bounded_free_message
            result=await bounded_free_message(app.db,app.google_calendar,app.settings,intent.start,intent.end,now)
            action=lambda:result
        elif intent.action in simple:
            if intent.action in {'briefing', 'weekly', 'time_usage'} and any(
                    value is not None for value in (intent.start, intent.end, intent.day, intent.end_day)):
                return clarify('目前摘要只支援今天、下週規劃及過去七個完整日分析。請確認要使用哪一個固定範圍。')
            action = await app.prepare_message(simple[intent.action], update_id=update_id, chat_id=chat_id)
        elif intent.action == 'task_schedule':
            if not persistent or not app.settings.enable_learning_calendar:
                return lambda: '請在已啟用排程的 Telegram 對話安排任務。'
            from . import task_slot
            result = await task_slot.preview(app.learning_calendar(), chat_id, selected,
                instruction, update_id, now, start=intent.start, minutes=intent.minutes, offer_conflicts=True)
            action = lambda: result
        elif intent.action == "task_create":
            if scheduling_window:
                parsed = await app.ai.parse_many(instruction)
                from . import task_review
                parsed = task_review.defer_inferred_course_tags(parsed, instruction)
                # The window belongs to the scheduling request, not an ambiguous deadline.
                for item in parsed:
                    item.timing.pop('uncertain', None)
                    item.timing.pop('scheduled', None)
                action = app.prepare_created_tasks(parsed, chat_id=chat_id, planning_window=scheduling_window, planning_minutes=intent.minutes)
            else:
                action = await app.prepare_message(text if not pending else instruction, update_id=update_id, chat_id=chat_id, create_only=True)
        elif intent.action == "task_edit":
            action = await app.prepare_message(f"/edit #{task_id} {instruction}", update_id=update_id)
        elif intent.action == "event_create":
            if not persistent:
                return lambda: "請在 Telegram 對話新增活動。"
            if not intent.title or not intent.event_category or not intent.start:
                return clarify("請補充活動名稱、分類及開始時間。")
            stated_minutes = explicit_event_minutes(text)
            if stated_minutes is not None:
                if not 1 <= stated_minutes <= 1440 or (intent.minutes is not None and intent.minutes != stated_minutes):
                    return clarify("活動時長與解析結果不一致，請確認開始時間及時長。")
                intent.minutes = int(stated_minutes)
            end = intent.end
            if end is None and intent.minutes is not None:
                end = intent.start + timedelta(minutes=intent.minutes)
            if (intent.start.utcoffset() is None or end is None or end.utcoffset() is None
                    or not timedelta(0) < end - intent.start <= timedelta(days=1)
                    or intent.start <= now
                    or (intent.minutes is not None and end - intent.start != timedelta(minutes=intent.minutes))):
                return clarify("請提供未來活動的開始與結束時間，或明確時長。")
            from .free_booking import preview_explicit_event
            result = preview_explicit_event(app.db, app.settings, chat_id, update_id,
                intent.title, intent.start, end, intent.event_category,
                '\n'.join(dict.fromkeys(filter(None, [intent.content, instruction, text]))), now,
                preview_content=intent.content if intent.content not in {text, instruction, intent.title} else None)
            action = lambda: result
        elif intent.action == 'task_complete' and app.settings.enable_learning_calendar:
            action = lambda: task_completion.complete(app.learning_calendar(), selected, intent.minutes, text, chat_id)
        elif intent.action == "task_complete":
            def action():
                current = app.tasks.list_open(for_display=True)
                if app.edit_conflict(current, selected):
                    return "任務已變更，請重新確認。沒有標記完成。"
                aliases = app.tasks.project_aliases()
                if not app.tasks.complete(task_id):
                    return "這項任務已結束。"
                return f"Completed {escape(selected['title'])}\n\n" + app.format_tasks(
                    [item for item in current if item["id"] != task_id], app.settings.tz, project_aliases=aliases)
        elif intent.action in {"plan_request", "plan_edit", "plan_feedback"}:
            if not app.settings.enable_learning_calendar:
                return lambda: "目前未啟用排程。"
            if intent.action == "plan_request":
                if not persistent:
                    return lambda: "請在 Telegram 對話安排任務。"
                if intent.minutes is not None and not 15 <= intent.minutes <= 180:
                    return clarify("每項工作時段需為 15 至 180 分鐘，請調整時長。", ids)
                targets = [by_id[i] for i in ids]
                def action():
                    current = app.tasks.list_open()
                    current_by_id = {task['id']: task for task in current}
                    if any(target['id'] not in current_by_id or
                        task_fields(current_by_id[target['id']]) != task_fields(target) for target in targets):
                        return "任務已變更，請重新確認要做的操作。"
                    options = {'window': scheduling_window} if scheduling_window else {}
                    reply = app.learning_calendar().request_proposals(ids, minutes=intent.minutes, immediate=True, **options)
                    if not reply[1]:
                        return reply[0]
                    return app.message_bundle({"text": reply[0], "planning_requested": True, "planning_task_ids": ids})
            elif intent.action == "plan_edit":
                from .temporal_constraints import literal_weekday_conflict
                conflict = literal_weekday_conflict(text, now)
                if conflict:
                    return clarify(conflict, ids)
                # Booked edits perform Calendar writes during preparation. A
                # classifier result must still refer to the task it observed.
                if app.edit_conflict(app.tasks.list_open(), selected):
                    return lambda: "任務已變更，請重新確認要做的操作。沒有調整行程。"
                cancelled = agendas.cancel_request(text)
                if cancelled:
                    from .gap_refill import keep_free
                    from .study_reschedule import cancel_booking
                    planner = app.learning_calendar()
                    state = planner.get(task_id) or {}
                    if state.get('status') != 'scheduled':
                        return lambda: '這項任務沒有可取消的預約時段。'
                    result = await cancel_booking(planner, selected, state, now, keep_gap=keep_free(text))
                    action = lambda: result
                else:
                    action = await app.prepare_message(f"/planedit {task_id} {instruction}", update_id=update_id)
            elif intent.outcome == 'done' or task_completion.explicit_done(instruction):
                action = lambda: task_completion.complete(app.learning_calendar(), selected, intent.minutes, text, chat_id)
            elif intent.minutes is None or intent.outcome is None:
                if intent.outcome is not None:
                    return clarify('這次大概投入多久？可以用分鐘或小時說。', ids)
                return clarify('這次是完成一部分，還是整項都完成了？', ids)
            else:
                action = await app.learning_calendar().prepare_feedback(selected, intent.outcome, intent.minutes, instruction)
        elif intent.action == "agenda":
            from .agenda_query import matching_events, empty_named_query, normalized
            if any(not normalized(term) or normalized(term) not in normalized(text) for term in intent.agenda_keywords):
                return clarify('請確認要查詢的活動名稱。沒有變更。')
            start, end = intent.start, intent.end
            if (not start or not end or start.utcoffset() is None or end.utcoffset() is None
                    or not timedelta(0) < end - start <= timedelta(days=7)):
                return clarify("想查哪一天、哪個時段的行程？")
            start, end = start.astimezone(app.settings.tz), end.astimezone(app.settings.tz)
            # Calendar uses an exclusive end; whole-day/evening queries include the final second.
            explicit_seconds = re.search(r"\d{1,2}:\d{2}:\d{2}|(?:點|点|時|时|分)\s*[0-9一二三四五六七八九十零〇]+秒", text)
            if ((end.hour, end.minute, end.second, end.microsecond) == (23, 59, 59, 0)
                    and not explicit_seconds and end + timedelta(seconds=1) - start <= timedelta(days=7)):
                end += timedelta(seconds=1)
            await app.google_calendar.verify_owner()
            events = await app.google_calendar.agenda(start, end)
            from .evening_agenda import window_agenda_messages
            events = matching_events(events, intent.agenda_keywords)
            if intent.agenda_keywords and not events:
                messages = [{"text": empty_named_query(intent.agenda_keywords, start, end), "parse_mode": "HTML"}]
            else:
                messages = window_agenda_messages(events, start, end, app.settings.tz, db=app.db)
            result = app.message_bundle(*messages)
            action = lambda: result
        elif intent.action == "event_reset":
            if not persistent or not app.settings.enable_learning_calendar:
                return lambda: 'Learning Calendar is not enabled. Nothing changed.'
            if not intent.reset_type:
                return clarify('要重建哪一類活動？例如 study、meeting 或 workout。')
            result = await event_reset.run(app.learning_calendar(),chat_id,intent.reset_type,
                (pending['instruction']+'\nOwner clarification: '+text) if pending and pending.get('action')=='event_reset' else text,
                update_id,now)
            action = lambda: result
        elif intent.action == "study_reset":
            if not persistent or not app.settings.enable_learning_calendar:
                return lambda: 'Learning Calendar is not enabled. Nothing changed.'
            result = await study_reset.run(app.learning_calendar(), chat_id,
                (pending['instruction'] + '\nOwner clarification: ' + text) if pending and pending.get('action') == 'study_reset' else text,
                update_id, now)
            action = lambda: result
        elif intent.action == "sequence_replan":
            if not persistent or not app.settings.enable_learning_calendar:
                return lambda: "Please use the connected Telegram scheduling chat."
            result = await sequence_replan.preview(app.learning_calendar(), chat_id, text, update_id, now=now)
            action = lambda: result
        elif intent.action == "study_replan" or (intent.action == "replan" and study_revision.is_correction(text)):
            if not persistent or not app.settings.enable_learning_calendar:
                return lambda: "請在已啟用排程的 Telegram 對話操作。"
            from .study_constraints import revision_instruction
            instruction=revision_instruction(text,recent)
            result = await study_revision.preview(app.learning_calendar(), chat_id, instruction, update_id, now=now)
            action = lambda: result
        elif intent.action in {"replan", "backward", "backward_progress"}:
            if not persistent or not app.settings.enable_learning_calendar:
                return lambda: "請在已啟用排程的 Telegram 對話操作。"
            if intent.action == "replan":
                result = await app.calendar_replan.preview(app.learning_calendar(), chat_id, text if focus_request else instruction, update_id, **({"focus_task": focus_target, "focus_window": (focus_request["start"], focus_request["end"])} if focus_request else {}))
            else:
                planner = app.BackwardPlanner(app.db, app.google_calendar, app.ai, app.settings)
                if intent.action == "backward":
                    result = await planner.preview(chat_id, instruction, update_id)
                else:
                    state = (app.db.get_task_action_state(f"backward:goal:{task_id}") if task_id
                             else planner.session(chat_id))
                    result = planner.progress(state["token"], chat_id) if state and state.get("token") else "尚無對應計畫。"
            action = lambda: result
        elif intent.action in {"reminder_create", "reminder_list", "reminder_cancel"}:
            if not persistent:
                return lambda: "請在 Telegram 對話管理提醒。"
            if intent.action == "reminder_cancel":
                if not intent.reference or intent.reference not in {item["token"] for item in reminder_items}:
                    return clarify("要取消哪一個提醒？請提供名稱或時間。")
                action = lambda: app.reminders.cancel(app.db, intent.reference, chat_id)
            else:
                result = await app.reminders.command(app.db, app.ai, app.google_calendar, app.settings,
                    "/reminders" if intent.action == "reminder_list" else "/remind " + instruction, chat_id, update_id)
                action = lambda: result
        elif intent.action == "classday":
            action = await app.prepare_message("/classday " + instruction, update_id=update_id)
        elif intent.action == "calendar_edit":
            if not intent.operation or not intent.day or (intent.operation == "term" and not intent.end_day):
                return clarify("要修改哪一天的掃描設定？")
            command = f"/calendar {intent.operation} {intent.day.isoformat()}"
            if intent.operation == "term":
                command += " " + intent.end_day.isoformat()
            action = await app.prepare_message(command, update_id=update_id)
        elif intent.action == "announcements":
            action = await app.prepare_message(f"/announcements {intent.page}", update_id=update_id)
        elif intent.action == "announcement":
            if not intent.reference or intent.reference not in {token for token, _ in bulletins}:
                return clarify("想看哪一則公告？請提供標題。")
            action = await app.prepare_message(f"/announcement {intent.reference} {intent.page}", update_id=update_id)
        elif intent.action == "mail_next":
            if not persistent or not app.settings.enable_gmail:
                return lambda: "目前未啟用郵件整理。"
            result = await app.mail_workflow().daily(backlog=True, request_key=str(update_id))
            reply = (f"還有 {result['waiting']} 封待處理，請先處理郵件卡片。"
                     if result.get("waiting") else "下一批已送出，請查看郵件卡片。")
            action = lambda: reply
        elif intent.action == "cancel":
            action = lambda: "已取消這次詢問。"
        else:
            return lambda: "請補充要處理的事項。沒有變更。"
    except (AIError, CalendarError, GmailError, ValueError) as error:
        return lambda reply=str(error): "未能完成這個要求，請稍後重試。\n" + escape(reply)

    def execute():
        def transaction():
            # Booked edits already validate and apply their ETag-protected move
            # during preparation; their own new state is not a stale-list race.
            if agenda_context is not None and intent.action not in {'plan_edit', 'task_schedule'} and not agendas.current(app.db, agenda_context):
                return agendas.STALE
            saved = app.db.get_task_action_state(key) if persistent else None
            # Recheck the task after external work; list positions never become mutation IDs.
            if selected and intent.action in {"task_edit", "task_complete", "plan_request"}:
                if app.edit_conflict(app.tasks.list_open(), selected):
                    return "任務已變更，請重新確認要做的操作。"
            result = action()
            if persistent:
                recent_targets = ids
                if intent.action == 'task_create' and isinstance(result, dict):
                    recent_targets = list(dict.fromkeys(message['task_id'] for message in result.get('messages', [])
                        if message.get('task_created') and message.get('task_id')))
                app.db._save_task_action_state(f'intent:recent:{chat_id}', {
                    'instruction': instruction, 'action': intent.action, 'task_ids': recent_targets,
                    'expires_at': (now + timedelta(minutes=10)).isoformat()})
            if saved and pending and saved.get("token") == pending.get("token"):
                app.db._save_task_action_state(key, {})
            return result
        return app.db._run_task_action(transaction) if persistent else transaction()
    return execute
