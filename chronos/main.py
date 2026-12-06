import asyncio
from uuid import uuid4
from html import escape
import hmac
import json
import logging
import re
from datetime import datetime, timedelta
from contextlib import asynccontextmanager
from collections.abc import Callable

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, Header, HTTPException, Request
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .database_metrics import snapshot as database_metrics_snapshot
from .job_health import tracked_job, KEY as JOB_HEALTH_KEY
from .db import create_database
from .ai import AIError, ExternalAI
from .ai_usage import AIUsageRecorder, format_ai_usage
from .settings import settings
from .tasks import (
    TASK_TIMING_LABELS,
    TaskService,
    format_task_block,
    format_tasks,
    parse_deterministic_edit,
    parse_literal_task,
    project_display_name,
)
from .telegram import TelegramClient
from .message_lifecycle import MAIL_READ_PREFIX, SECONDS, drain_messages
from .reply_voice import creation_messages
from .reset_replies import ResetInProgress
from .runtime_health import (
    RuntimeConfigurationError,
    configured_components,
    readiness_snapshot,
    validate_runtime_security,
)
from .task_actions import UndoConflict
from .deadline_reminders import send_deadline_reminders
from .free_time import free_slot_offer
from .reply_policy import conversational_reply
from . import reminders
from . import calendar_replan
from .backward_planning import BackwardPlanner
from .free_booking import bind_booking_request, bind_free_message, preview_free_event, free_booking_callback
from . import task_review
from . import course_habits
from . import assignment_access
from . import preferences
from .evening_agenda import send_evening_agenda, send_today_agenda
from . import agenda_context
from .task_timing import display_time, task_sort_key, timing_details
from .study_scheduler import tick_study, notify_study_failures
from .gmail import GmailClient, GmailError
from .mail_workflow import MailWorkflow
from .google_calendar import GoogleCalendar, CalendarError
from .learning_calendar import LearningCalendar, study_window, PROGRESS_COMPLETED_ACK

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("chronos")

db = create_database(settings)
tasks = TaskService(db, settings.tz, settings=settings)
ai_usage = AIUsageRecorder(db, settings.tz)
ai = ExternalAI(settings, usage=ai_usage, preference_source=lambda:
                preferences.read(db, settings.telegram_chat_id) if settings.telegram_chat_id is not None else {})
telegram = TelegramClient(settings.telegram_bot_token, expiry_store=lambda: db)
gmail = GmailClient(settings)
google_calendar = GoogleCalendar(settings)
scheduler = AsyncIOScheduler(timezone=settings.tz)

HELP_TEXT = (
    "<b>Chronos</b>\n\n"
    "「報告改到星期五交」\n"
    "「今晚幫我空出來」\n"
    "「明天下午有什麼安排？」"
)
HELP_SECTIONS = {
    "tasks": "<b>任務</b>\n直接說「新增買牛奶」「報告做完了」，或回覆任務卡說「延到明天」。",
    "study": "<b>計畫</b>\n直接說「重排所有讀書行程」或「重排所有會議」。未指定類型時會先追問，範圍明確時直接執行。",
    "backward": "<b>期限規劃</b>\n直接說「幫我拆解下週五要交的報告，每天最多90分鐘」。確認後才建立任務與行程。",
    "assignments": "<b>作業</b>\n已追蹤作業會出現在 /task。不代寫或提交作業。",
}
# Empty markup also clears category buttons when returning from an old help card.
HELP_KEYBOARD = {"inline_keyboard": []}
HELP_BACK_KEYBOARD = {
    "inline_keyboard": [[{"text": "返回", "callback_data": "help:index"}]]
}

CLEAR_CONFIRM_TEXT = "要刪掉所有任務嗎？刪掉後就不能復原"
CLEAR_KEYBOARD = {
    "inline_keyboard": [
        [{"text": "刪除所有任務", "callback_data": "clear:confirm"}],
        [{"text": "取消", "callback_data": "clear:cancel"}],
    ]
}


def task_list_text(items: list[dict] | None = None) -> str:
    return format_tasks(
        tasks.list_open(for_display=True) if items is None else items,
        settings.tz,
        project_aliases=tasks.project_aliases(),
    )


def message_bundle(*messages: dict) -> dict:
    return {"messages": list(messages)}


def record_course_progress_reply(
    prompt_id: int, message_id: int, text: str, *, local_date
) -> str | dict:
    """Record course progress and return only its acknowledgement."""
    remembered = course_habits.remember_reply(db, prompt_id, text)
    return remembered or db.record_course_reply(prompt_id, message_id, text, local_date=local_date)


def task_edit_keyboard(items: list[dict]) -> dict:
    return {"inline_keyboard": [[{"text": f"修改 · {task['title'][:40]}",
                                  "callback_data": f"task:edit:{task['id']}"}] for task in items[:50]]}


def task_card(task: dict, text: str) -> dict:
    if (task.get("timing") or {}).get("uncertain"):
        text += "\n\n這個時間是要完成的期限，還是打算處理這項工作的日期？直接回覆即可。"
    return {"text": text, "parse_mode": "HTML", "task_id": task["id"],
            "reply_markup": task_edit_keyboard([task])}


def edit_conflict(items: list[dict], expected: dict) -> bool:
    latest = next((item for item in items if item["id"] == expected["id"]), None)
    return latest is not None and any(latest.get(key) != expected.get(key)
                                      for key in ("title", "due_at", "project", "timing"))


def pending_edit_keyboard(update_id: int, position: int) -> dict:
    return {
        "inline_keyboard": [
            [{"text": f"Retry editing Task {position}", "callback_data": f"edit:retry:{update_id}"}],
            [{"text": f"Cancel saved edit for Task {position}", "callback_data": f"edit:cancel:{update_id}"}],
        ]
    }


def format_update_summary(
    position: int,
    before: dict,
    after: dict,
    *,
    tag_alias: tuple[str, str] | None = None,
    aliases: dict[str, str] | None = None,
) -> str:
    aliases = dict(aliases or {})
    if tag_alias:
        aliases[tag_alias[0]] = tag_alias[1]
    lines = [f"<b>更新了第 {position} 項任務</b>"]
    changes: list[tuple[str, str, str]] = []
    if before["title"] != after["title"]:
        changes.append(("標題", before["title"], after["title"]))
    old_times = dict(timing_details(before, settings.tz))
    new_times = dict(timing_details(after, settings.tz))
    for label in dict.fromkeys([*old_times, *new_times]):
        if old_times.get(label) != new_times.get(label):
            changes.append((TASK_TIMING_LABELS[label], old_times.get(label, "未設定"), new_times.get(label, "未設定")))
    if before.get("project") != after.get("project"):
        old_tag = _display_tag(before.get("project"), aliases)
        new_tag = _display_tag(after.get("project"), aliases)
        changes.append(("標籤", old_tag, new_tag))
    for label, old, new in changes:
        lines.extend(["", f"<b>{label}</b>", f"<b>原本</b> {escape(old)}", f"<b>改成</b> {escape(new)}"])
    if tag_alias:
        project, alias = tag_alias
        lines.extend([
            "",
            "<b>標籤顯示名稱</b>",
            f"{escape(project)} 現在顯示為 #{escape(alias)}",
        ])
    if not changes and not tag_alias:
        lines[0] = f"<b>第 {position} 項任務沒有變更</b>"
    return "\n".join(lines)


def _display_due(value: str | None) -> str:
    return display_time(value, settings.tz)


def _display_tag(value: str | None, aliases: dict[str, str]) -> str:
    return f"#{project_display_name(value, aliases)}" if value else "未設定"


def clear_tasks_reply() -> str:
    deleted = tasks.clear()
    # The clear operation runs inside the same Firestore transaction as the
    # update receipt. Firestore forbids reads after the first write, and the
    # post-clear state is already known without another query.
    return f"已刪除 {deleted} 項任務，現在沒有待辦了"


@drain_messages(lambda: telegram)
@tracked_job(lambda: db)
async def send_daily_tasks() -> None:
    if settings.telegram_chat_id and telegram.enabled:
        if settings.enable_learning_calendar:
            from .executive_reports import scheduled
            await scheduled(db, google_calendar, telegram, settings)
            return
        result = await telegram.send_message(
            settings.telegram_chat_id,
            format_tasks(
                tasks.list_open(for_display=True), settings.tz, project_aliases=tasks.project_aliases()
            ),
            parse_mode="HTML",
        )
        if not result.get("ok"):
            code = result.get("error_code", "unknown")
            raise RuntimeError(f"Telegram daily delivery failed with code {code}")


@asynccontextmanager
async def lifespan(_: FastAPI):
    validate_runtime_security(settings)
    db.initialize()
    if settings.enable_gmail:
        mail_workflow().require_config()
    if settings.enable_internal_scheduler:
        scheduler.add_job(run_reminder_tick, "interval", minutes=1, id="personal_reminders", replace_existing=True, max_instances=1)
        scheduler.add_job(send_daily_tasks, "cron", hour=8, minute=0, id="daily_tasks", replace_existing=True)
        scheduler.add_job(run_deadline_reminders, "interval", minutes=5, id="deadline_reminders", replace_existing=True, max_instances=1)
        if settings.enable_learning_calendar:
            scheduler.add_job(run_today_agenda, "cron", minute="*/5", timezone="Asia/Taipei",
                              id="morning_agenda", replace_existing=True, max_instances=1)
            scheduler.add_job(run_nightly_planning, "cron", hour=21, minute=0, timezone="Asia/Taipei",
                              id="nightly_planning", replace_existing=True, max_instances=1)
            scheduler.add_job(run_evening_agenda, "cron", hour=21, minute=0, timezone="Asia/Taipei",
                              id="evening_agenda", replace_existing=True)
        if settings.enable_gmail:
            scheduler.add_job(send_daily_mail, "cron", hour=7, minute=0, timezone="Asia/Taipei",
                              id="daily_mail", replace_existing=True)
        if settings.enable_study_tracking:
            scheduler.add_job(run_study_tick, "cron", second=0, id="study_tracking", replace_existing=True)
        scheduler.start()
    if settings.public_base_url and telegram.enabled:
        url = f"{settings.public_base_url.rstrip('/')}/telegram/webhook"
        try:
            result = await telegram.set_webhook(url, settings.telegram_webhook_secret)
            if not result.get("ok"):
                raise RuntimeError(f"Telegram webhook registration failed with code {result.get('error_code', 'unknown')}")
        except Exception:
            logger.exception("Telegram webhook setup failed")
    yield
    if settings.enable_internal_scheduler:
        scheduler.shutdown(wait=False)


app = FastAPI(title="Chronos", lifespan=lifespan)


async def flush_message_expirations():
    try:
        await telegram.flush_expirations()
    except Exception:
        logger.warning("Telegram message cleanup pending")


@app.middleware("http")
async def expire_passive_messages(request, call_next):
    response = await call_next(request)
    owner_message = getattr(request.state, "owner_message_expiry", None)
    if response.status_code < 400 and owner_message is not None:
        chat_id, message_id, deadline = owner_message
        try:
            await telegram.track_delivery(
                {"ok": True, "result": {"message_id": message_id}},
                chat_id, requires_reply=False, deadline=deadline,
            )
        except Exception:
            logger.warning("Owner Telegram message cleanup could not be scheduled")

    notifying = request.method == "POST" and request.url.path.startswith(("/telegram/", "/internal/"))
    local = getattr(getattr(telegram, 'expiry', None), 'tasks', ())
    if notifying and (local or response.status_code < 400):
        if request.url.path.startswith("/telegram/"):
            # Persist delivery before acknowledging the update. Expiry is later,
            # so it must not delay Telegram from delivering the next update.
            response.background = BackgroundTask(flush_message_expirations)
        else:
            await flush_message_expirations()
    return response


@app.exception_handler(ResetInProgress)
async def reset_in_progress(request: Request, error: ResetInProgress):
    return JSONResponse(status_code=503, content={'detail': 'The original reset is still running; retry this update later'})


def mail_workflow():
    return MailWorkflow(db, gmail, telegram, ai, settings, calendar=google_calendar)


def learning_calendar():
    return LearningCalendar(db, google_calendar, telegram, settings, ai=ai)


async def completion_reply_text(message, options):
    release = message.get("completion_release")
    if not release:
        return message["text"]
    from .task_completion import cancel_future
    planner = learning_calendar()
    result = await cancel_future(planner, release["task_id"], release["token"])
    state = planner.get(release["task_id"]) or {}
    if state.get("completion_cleanup", {}).get("status") != "cancelled":
        options["reply_markup"] = {"inline_keyboard": [[{
            "text": "重試調整原時段",
            "callback_data": f"learn:completecancel:{release['task_id']}:{release['token']}",
        }]]}
    return message["text"] + "\n" + result


async def deliver_learning_reply(chat_id, update_id, receipt):
    cleanup_ids = [identifier for part in receipt.get('messages', [])
                   for identifier in part.get('resolved_learning_prompt_ids', [])]
    if receipt["delivered"]:
        if cleanup_ids:
            await delete_telegram_messages(chat_id, *cleanup_ids)
        return
    if any(m.get('event_reset_result') or m.get('task_reflow_result') for m in receipt.get('messages',[])):
        for count,part in enumerate(receipt['messages'][receipt.get('delivered_count',0):],receipt.get('delivered_count',0)+1):
            result = await telegram.send_message(chat_id,part['text'],
                **{k:part[k] for k in ('parse_mode','reply_markup','requires_response','delete_after_seconds') if k in part})
            if not result.get('ok'):
                raise HTTPException(status_code=502,detail='Event rebuild receipt delivery pending')
            db.mark_update_message_delivered(update_id,count)
        db.mark_update_delivered(update_id)
        return
    if any(m.get('replan_token') or m.get('replan_preview_token') for m in receipt.get('messages', [])):
        for count, part in enumerate(receipt['messages'][receipt.get('delivered_count', 0):], receipt.get('delivered_count', 0)+1):
            result = await telegram.send_message(chat_id, part['text'],
                **{k: part[k] for k in ('parse_mode', 'reply_markup', 'requires_response', 'delete_after_seconds') if k in part})
            if not result.get('ok') or result.get('result', {}).get('message_id') is None:
                raise HTTPException(status_code=502, detail='Calendar preview delivery pending')
            calendar_replan.bind(db, chat_id, result['result']['message_id'], part)
            db.mark_update_message_delivered(update_id, count)
        db.mark_update_delivered(update_id)
        return
    if any(m.get('task_review') for m in receipt.get('messages', [])):
        messages = receipt['messages']
        for count, part in enumerate(messages[receipt.get('delivered_count', 0):], receipt.get('delivered_count', 0) + 1):
            result = await telegram.send_message(chat_id, part['text'],
                **{k: part[k] for k in ('parse_mode', 'reply_markup', 'requires_response', 'delete_after_seconds') if k in part})
            if not result.get('ok') or (part.get('task_review') and result.get('result', {}).get('message_id') is None):
                raise HTTPException(status_code=502, detail='Task suggestion delivery pending')
            if part.get('task_review'):
                task_review.bind(db, chat_id, result['result']['message_id'], part)
            db.mark_update_message_delivered(update_id, count)
        db.mark_update_delivered(update_id)
        return
    if any(m.get('backward_plan') for m in receipt.get('messages', [])):
        for count, part in enumerate(receipt['messages'][receipt.get('delivered_count', 0):], receipt.get('delivered_count', 0)+1):
            result = await telegram.send_message(chat_id, part['text'],
                **{k: part[k] for k in ('parse_mode', 'reply_markup', 'requires_response', 'delete_after_seconds') if k in part})
            if not result.get('ok') or result.get('result', {}).get('message_id') is None:
                raise HTTPException(status_code=502, detail='Backward preview delivery pending')
            BackwardPlanner(db, google_calendar, ai, settings).bind(chat_id, result['result']['message_id'], part)
            db.mark_update_message_delivered(update_id, count)
        db.mark_update_delivered(update_id)
        return
    message = (receipt.get("messages") or [{"text": receipt["reply"]}])[0]
    options = {key: message[key] for key in ("parse_mode", "reply_markup", "requires_response", "delete_after_seconds") if key in message}
    reply_text = await completion_reply_text(message, options)
    result = await telegram.send_message(chat_id, reply_text, **options)
    if not result.get("ok"):
        raise HTTPException(status_code=502, detail="Planning reply pending")
    if message.get("free_booking") and result.get("result", {}).get("message_id") is not None:
        bind_free_message(db, chat_id, result["result"]["message_id"], message)
    if result.get("result", {}).get("message_id") is not None:
        calendar_replan.bind(db, chat_id, result["result"]["message_id"], message)
    if message.get("learning_recovery"):
        from .session_recovery import bind
        message_id = result.get("result", {}).get("message_id")
        if message_id is None:
            raise HTTPException(status_code=502, detail="Recovery prompt ID missing")
        bind(learning_calendar(), message_id, message)
    if message.get("learning_edit"):
        message_id = result.get("result", {}).get("message_id")
        if message_id is None:
            raise HTTPException(status_code=502, detail="Planning prompt ID missing")
        binding = {**message['learning_edit'], 'prompt_message_id': message_id}
        db.mutate_task_action_state(f"learning:edit-message:{chat_id}:{message_id}", lambda old: binding)
        db.mutate_task_action_state(f"learning:edit-chat:{chat_id}", lambda old: {**binding,
            "expires_at": (datetime.now(settings.tz) + timedelta(hours=2)).isoformat()})
    if message.get("learning_menu"):
        message_id = result.get("result", {}).get("message_id")
        if message_id is None:
            raise HTTPException(status_code=502, detail="Planning menu ID missing")
        menu = message["learning_menu"]
        previous = learning_calendar().get(menu["task_id"]) or {}
        saved = learning_calendar().update(menu["task_id"], lambda old: {**old, "edit_message_id": message_id}
            if old and old.get("token") == menu["token"] and old["status"] == "editing" else old)
        if saved and saved.get("edit_message_id") == message_id:
            learning_calendar().retire(previous.get("edit_message_id"))
    if message.get("learning_proposal"):
        message_id = result.get("result", {}).get("message_id")
        if message_id is None:
            raise HTTPException(status_code=502, detail="Execution plan ID missing")
        proposal = message["learning_proposal"]
        previous = learning_calendar().get(proposal["task_id"]) or {}
        saved = learning_calendar().update(proposal["task_id"], lambda old: {**old, "message_id": message_id}
            if old and old.get("token") == proposal["token"] and old["status"] == proposal.get("status", "proposed") else old)
        if saved and saved.get("message_id") == message_id:
            learning_calendar().retire(previous.get("message_id"), previous.get("edit_message_id"))
    if message.get("learning_dialogue"):
        binding = message["learning_dialogue"]
        message_id = result.get("result", {}).get("message_id")
        if message_id is None:
            raise HTTPException(status_code=502, detail="Scheduling reply ID missing")
        db.mutate_task_action_state(f"learning:dialogue:{chat_id}:{message_id}", lambda old: binding)
        if binding.get("first") or binding.get("alternative") or binding.get("follow"):
            db.mutate_task_action_state(f"learning:dialogue-pending:{chat_id}", lambda old: binding)
    db.mark_update_delivered(update_id)
    if cleanup_ids:
        await delete_telegram_messages(chat_id, *cleanup_ids)



async def delete_telegram_messages(chat_id: int, *message_ids: int | None) -> None:
    """Delete resolved interaction cards; repeated cleanup is safe."""
    for message_id in dict.fromkeys(message_id for message_id in message_ids if message_id is not None):
        result = await telegram.request("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
        missing = (result.get("error_code") == 400
                   and "message to delete not found" in result.get("description", "").lower())
        if not result.get("ok") and not missing:
            raise HTTPException(status_code=502, detail="Mail interaction cleanup pending")


@drain_messages(lambda: telegram)
@tracked_job(lambda: db)
async def send_daily_mail():
    if not settings.enable_gmail:
        return {"enabled": False}
    try:
        return await mail_workflow().daily()
    except GmailError as error:
        logger.warning("Mail digest: %s", error)
        raise HTTPException(status_code=503, detail=str(error)) from None


@app.get("/internal/mail/status")
async def mail_status(x_chronos_scheduler_secret: str | None = Header(default=None)) -> dict:
    if not settings.scheduler_secret:
        raise HTTPException(status_code=503, detail="Scheduler endpoint is not configured")
    if not hmac.compare_digest(x_chronos_scheduler_secret or "", settings.scheduler_secret):
        raise HTTPException(status_code=403, detail="Invalid scheduler credential")
    try:
        mail_workflow().require_config()
        account = await gmail.verify_account()
        chat = await telegram.request("getChat", {"chat_id": settings.telegram_chat_id})
        if not chat.get("ok") or chat.get("result", {}).get("id") != settings.telegram_chat_id:
            raise GmailError("Telegram owner chat could not be verified")
        return {"enabled": True, "gmail_account": account, "telegram_connected": True,
                "send_enabled": True, "send_requires_confirmation": True,
                "automatic_send_enabled": False, "timezone": "Asia/Taipei"}
    except GmailError as error:
        raise HTTPException(status_code=503, detail=str(error)) from None


@drain_messages(lambda: telegram)
@tracked_job(lambda: db)
async def run_study_tick() -> dict:
    await reminders.tick(db, telegram, settings)
    if not settings.enable_study_tracking:
        return {"enabled": False}
    if not settings.telegram_chat_id or not telegram.enabled:
        raise HTTPException(status_code=503, detail="Planning delivery is not configured")
    now = datetime.now(settings.tz)
    from .calendar_sync import sync_calendar
    from .calendar_scheduler import tick_calendar
    calendar_sync_result = await sync_calendar(db, now)
    calendar_result = await tick_calendar(db, telegram, settings.telegram_chat_id, now,
                                          sync_result=calendar_sync_result)
    result = await tick_study(db, telegram, settings.telegram_chat_id, now)
    from .assignment_scheduler import tick_assignments
    assignment_result = await tick_assignments(db, telegram, settings.telegram_chat_id, now)
    from .announcement_scheduler import tick_announcements
    announcement_result = await tick_announcements(db, telegram, settings.telegram_chat_id, now)
    notices = await notify_study_failures(db, telegram, settings.telegram_chat_id, now)
    return {**result, **assignment_result, **announcement_result, **notices,
            **calendar_sync_result, **calendar_result}


@app.post("/internal/study")
async def trigger_study(x_chronos_scheduler_secret: str | None = Header(default=None)) -> dict:
    if not settings.scheduler_secret:
        raise HTTPException(status_code=503, detail="Scheduler endpoint is not configured")
    if not hmac.compare_digest(x_chronos_scheduler_secret or "", settings.scheduler_secret):
        raise HTTPException(status_code=403, detail="Invalid scheduler credential")
    return await run_study_tick()


class TelegramChat(BaseModel):
    model_config = ConfigDict(strict=True)
    id: int = Field(ge=-(2**63), le=2**63 - 1)
    type: str | None = None


class TelegramReplyReference(BaseModel):
    model_config = ConfigDict(strict=True)
    message_id: int = Field(gt=0)


class TelegramPhoto(BaseModel):
    model_config = ConfigDict(strict=True)
    file_id: str = Field(min_length=1, max_length=1024)
    width: int = Field(gt=0)
    height: int = Field(gt=0)


class TelegramMessage(BaseModel):
    model_config = ConfigDict(strict=True)
    chat: TelegramChat
    text: str | None = None
    caption: str | None = None
    photo: list[TelegramPhoto] = Field(default_factory=list, max_length=20)
    message_id: int | None = Field(default=None, gt=0)
    date: int | None = Field(default=None,ge=0)
    reply_to_message: TelegramReplyReference | None = None


class TelegramCallbackQuery(BaseModel):
    model_config = ConfigDict(strict=True)
    id: str = Field(min_length=1, max_length=128)
    message: TelegramMessage
    data: str | None = None


class TelegramUpdate(BaseModel):
    model_config = ConfigDict(strict=True)
    update_id: int = Field(ge=0, le=2**63 - 1)
    message: TelegramMessage | None = None
    edited_message: TelegramMessage | None = None
    callback_query: TelegramCallbackQuery | None = None


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.get("/live")
async def live() -> dict:
    return {"status": "live"}


@app.get("/ready")
def ready() -> dict:
    try:
        return readiness_snapshot(db, settings)
    except (RuntimeConfigurationError, OSError, RuntimeError, ValueError):
        raise HTTPException(status_code=503, detail="Service is not ready") from None


@app.get("/internal/status")
async def internal_status(x_chronos_scheduler_secret: str | None = Header(default=None)) -> dict:
    if not settings.scheduler_secret:
        raise HTTPException(status_code=503, detail="Scheduler endpoint is not configured")
    if not hmac.compare_digest(x_chronos_scheduler_secret or "", settings.scheduler_secret):
        raise HTTPException(status_code=403, detail="Invalid scheduler credential")
    snapshot = configured_components(settings)
    try:
        await run_in_threadpool(readiness_snapshot, db, settings)
    except (RuntimeConfigurationError, OSError, RuntimeError, ValueError):
        snapshot["readiness"] = "failed"
    else:
        snapshot["readiness"] = "ready"
    if telegram.enabled:
        try:
            webhook = await telegram.request("getWebhookInfo", {})
        except Exception:
            snapshot["telegram_webhook"] = "unknown"
        else:
            configured_url = f"{settings.public_base_url.rstrip('/')}/telegram/webhook"
            actual_url = webhook.get("result", {}).get("url") if webhook.get("ok") else None
            snapshot["telegram_webhook"] = "configured" if configured_url and actual_url == configured_url else "mismatch"
    snapshot["database_operations"] = database_metrics_snapshot()
    snapshot["jobs"] = await run_in_threadpool(db.get_task_action_state, JOB_HEALTH_KEY) or {}
    snapshot["reminders"] = await run_in_threadpool(reminders.health_snapshot, db)
    return snapshot


@app.post("/internal/mail/backlog")
async def trigger_mail_backlog(x_chronos_scheduler_secret: str | None = Header(default=None)) -> dict:
    if not settings.scheduler_secret or not hmac.compare_digest(x_chronos_scheduler_secret or "", settings.scheduler_secret):
        raise HTTPException(status_code=403, detail="Invalid scheduler credential")
    try:
        return await mail_workflow().daily(backlog=True, request_key="bootstrap")
    except GmailError as error:
        raise HTTPException(status_code=503, detail=str(error)) from None


@app.post("/internal/mail/daily")
async def trigger_daily_mail(x_chronos_scheduler_secret: str | None = Header(default=None)) -> dict:
    if not settings.scheduler_secret:
        raise HTTPException(status_code=503, detail="Scheduler endpoint is not configured")
    if not hmac.compare_digest(x_chronos_scheduler_secret or "", settings.scheduler_secret):
        raise HTTPException(status_code=403, detail="Invalid scheduler credential")
    return await send_daily_mail()


@drain_messages(lambda: telegram)
@tracked_job(lambda: db)
async def run_reminder_tick():
    return await reminders.tick(db, telegram, settings)


@drain_messages(lambda: telegram)
@tracked_job(lambda: db)
async def run_deadline_reminders():
    from .evening_agenda import expire_legacy_agenda
    from .task_calendar_visibility import sync_task_calendar
    observations = await sync_task_calendar(db, google_calendar, settings)
    if observations and settings.learning_auto_accept and settings.telegram_chat_id:
        from .gap_refill import reconcile_external
        reply = await reconcile_external(learning_calendar(), observations, datetime.now(settings.tz))
        if reply:
            await telegram.send_message(settings.telegram_chat_id, reply, parse_mode="HTML")
    await expire_legacy_agenda(db, telegram, settings, datetime.now(settings.tz))
    await reminders.tick(db, telegram, settings)
    error = None
    try:
        result = await send_deadline_reminders(db, telegram, settings)
    except RuntimeError as failure:
        if not settings.enable_learning_calendar:
            raise
        result, error = {}, failure
    if settings.enable_learning_calendar:
        result["learning"] = await learning_calendar().tick()
    if error:
        raise error
    return result


@app.post("/internal/deadlines")
async def trigger_deadline_reminders(x_chronos_scheduler_secret: str | None = Header(default=None)) -> dict:
    if not settings.scheduler_secret or not hmac.compare_digest(x_chronos_scheduler_secret or "", settings.scheduler_secret):
        raise HTTPException(status_code=403, detail="Invalid scheduler credential")
    try:
        return await run_deadline_reminders()
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail="Deadline reminder delivery requires retry or inspection") from error


def require_learning_scheduler_secret(value):
    if not settings.scheduler_secret or not hmac.compare_digest(value or "", settings.scheduler_secret):
        raise HTTPException(status_code=403, detail="Invalid scheduler credential")


@app.get('/internal/reports/{kind}')
async def executive_report_preview(kind: str, x_chronos_scheduler_secret: str | None = Header(default=None)):
    """Authenticated read-only reports for operators; never send notifications."""
    require_learning_scheduler_secret(x_chronos_scheduler_secret)
    if kind not in {'brief', 'week', 'time'}:
        raise HTTPException(status_code=404, detail='Unknown report')
    from .executive_reports import report
    try:
        return JSONResponse({'release': settings.release_sha, 'messages': await report(kind, db, google_calendar, settings)},
                            headers={'Cache-Control': 'no-store'})
    except CalendarError:
        raise HTTPException(status_code=503, detail='Calendar data is unavailable or incomplete') from None


@drain_messages(lambda: telegram)
@tracked_job(lambda: db)
async def run_evening_agenda():
    return await send_evening_agenda(db, google_calendar, telegram, settings)


@tracked_job(lambda: db)
async def run_today_agenda():
    return await send_today_agenda(db, google_calendar, telegram, settings)


@app.post("/internal/agenda/tomorrow")
async def trigger_evening_agenda(x_chronos_scheduler_secret: str | None = Header(default=None)):
    require_learning_scheduler_secret(x_chronos_scheduler_secret)
    try:
        return await run_evening_agenda()
    except (CalendarError, RuntimeError):
        raise HTTPException(status_code=503, detail="Tomorrow agenda delivery requires retry or inspection") from None


@app.post("/internal/agenda/today")
async def trigger_today_agenda(x_chronos_scheduler_secret: str | None = Header(default=None)):
    require_learning_scheduler_secret(x_chronos_scheduler_secret)
    try:
        return await run_today_agenda()
    except (CalendarError, RuntimeError):
        raise HTTPException(status_code=503, detail="Today's agenda delivery requires retry or inspection") from None


@drain_messages(lambda: telegram)
@tracked_job(lambda: db)
async def run_nightly_planning():
    return await learning_calendar().nightly_proposals()


@app.post("/internal/learning/nightly")
async def trigger_nightly_planning(x_chronos_scheduler_secret: str | None = Header(default=None)):
    require_learning_scheduler_secret(x_chronos_scheduler_secret)
    try:
        return await run_nightly_planning()
    except (CalendarError, RuntimeError):
        raise HTTPException(status_code=503, detail="Nightly planning requires retry or inspection") from None


@app.get("/internal/learning/status")
async def learning_status(x_chronos_scheduler_secret: str | None = Header(default=None)):
    require_learning_scheduler_secret(x_chronos_scheduler_secret)
    if not settings.enable_learning_calendar:
        return {"enabled": False}
    try:
        await google_calendar.verify_owner()
        now = datetime.now(settings.tz)
        await google_calendar.busy(now, now + timedelta(days=1))
    except CalendarError as error:
        raise HTTPException(status_code=503, detail=str(error)) from None
    return {"enabled": True, "calendar_read_verified": True, "approval_required": True,
        "start_hour": settings.learning_start_hour, "end_hour": settings.learning_end_hour,
        "default_minutes": settings.learning_minutes, "daily_class_and_study_minutes": settings.learning_daily_minutes}


@app.post("/internal/learning")
async def learning_tick(x_chronos_scheduler_secret: str | None = Header(default=None)):
    require_learning_scheduler_secret(x_chronos_scheduler_secret)
    await reminders.tick(db, telegram, settings)
    try:
        return await learning_calendar().tick()
    except CalendarError as error:
        raise HTTPException(status_code=503, detail=str(error)) from None


@app.post("/internal/daily")
async def trigger_daily_tasks(x_chronos_scheduler_secret: str | None = Header(default=None)) -> dict:
    if not settings.scheduler_secret:
        raise HTTPException(status_code=503, detail="Scheduler endpoint is not configured")
    if not hmac.compare_digest(x_chronos_scheduler_secret or "", settings.scheduler_secret):
        raise HTTPException(status_code=403, detail="Invalid scheduler credential")
    await send_daily_tasks()
    return {"ok": True}


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request, x_telegram_bot_api_secret_token: str | None = Header(default=None)) -> dict:
    if settings.telegram_webhook_secret and not hmac.compare_digest(
        x_telegram_bot_api_secret_token or "", settings.telegram_webhook_secret
    ):
        raise HTTPException(status_code=403, detail="Invalid webhook credential")
    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Webhook body must be valid JSON") from None
    try:
        update = TelegramUpdate.model_validate(payload)
    except ValidationError:
        raise HTTPException(
            status_code=422,
            detail="Invalid webhook shape: check update_id, message or callback_query, chat, and text",
        ) from None
    source_message = update.edited_message or update.message or (update.callback_query.message if update.callback_query else None)
    if source_message is None:
        return {"ok": True}
    chat_id = source_message.chat.id
    if settings.telegram_chat_id and chat_id != settings.telegram_chat_id:
        raise HTTPException(status_code=403, detail="Unauthorized chat")
    if (update.message is source_message and settings.telegram_webhook_secret
            and chat_id == settings.telegram_chat_id and source_message.chat.type == "private"
            and source_message.message_id is not None and source_message.date is not None):
        request.state.owner_message_expiry = (chat_id, source_message.message_id, source_message.date + SECONDS)
    update_id = update.update_id
    if update.callback_query and (update.callback_query.data or "").startswith("bd:"):
        from .study_reschedule import receipt_key
        matched = re.fullmatch(r"bd:([0-9]{1,19}):([a-f0-9]{32})", update.callback_query.data)
        if not matched or chat_id != settings.telegram_chat_id or source_message.chat.type != "private":
            raise HTTPException(status_code=403, detail="Invalid booking confirmation")
        task_id, review_id = int(matched[1]), matched[2]
        receipt = db.get_update(update_id)
        if receipt is None:
            planner = learning_calendar()
            state = planner.get(task_id) or {}
            applied = db.get_task_action_state(receipt_key(update_id)) or {}
            reply = applied.get("reply")
            if reply is None:
                try:
                    reply = await planner.revise(task_id, state.get("token"), "drift:" + review_id,
                                                 update_id=update_id, review_id=review_id)
                except CalendarError as error:
                    reply = str(error)
            receipt = db.process_update(update_id, lambda: reply)
        await deliver_learning_reply(chat_id, update_id, receipt)
        await telegram.answer_callback_query(update.callback_query.id)
        if source_message.message_id and (db.get_task_action_state(receipt_key(update_id)) or {}).get("reply"):
            await telegram.request("deleteMessage", {"chat_id": chat_id, "message_id": source_message.message_id})
        return {"ok": True}
    if update.callback_query:
        from .assignment_scan import NO_NEW_NOTICE_PREFIX, acknowledge_no_new_notice
        data = update.callback_query.data or ""
        if data.startswith((NO_NEW_NOTICE_PREFIX, MAIL_READ_PREFIX)):
            message_id = source_message.message_id
            if chat_id == settings.telegram_chat_id and source_message.chat.type == "private" and message_id is not None:
                now = datetime.now(settings.tz)
                if re.fullmatch(r"assignment-scan:[0-9]{4}-[0-9]{2}-[0-9]{2}:no-new", data):
                    await acknowledge_no_new_notice(db, telegram, chat_id, data, message_id, now)
                elif settings.enable_gmail and re.fullmatch(
                        r"mail-digest-read:(?:daily:[0-9]{4}-[0-9]{2}-[0-9]{2}|batch:[0-9]+):screening-digest:[0-9]+", data):
                    await mail_workflow().acknowledge_digest(data[len(MAIL_READ_PREFIX):], message_id, now)
            await telegram.answer_callback_query(update.callback_query.id)
            return {"ok": True}
    saved_reply = db.get_update(update_id)
    if saved_reply and any(part.get('resolved_learning_prompt_ids') for part in saved_reply.get('messages', [])):
        await deliver_learning_reply(chat_id, update_id, saved_reply)
        return {'ok': True}
    request_context = {'request_date':source_message.date} if source_message.date is not None else {}
    if update.message:
        # Booked edits commit their verified result and acknowledgement together.
        # Recover that reply before routing a retried update against newer state.
        from .study_reschedule import receipt_key
        applied_edit = db.get_task_action_state(receipt_key(update_id))
        if applied_edit and db.get_update(update_id) is None:
            if 'reply' in applied_edit:
                reply = applied_edit['reply']
            else:
                # Binding was saved before PATCH. Resume its original target,
                # never rerun a model against a potentially different task list.
                try:
                    reply = await learning_calendar().revise(applied_edit['task_id'], applied_edit['token'],
                                                            'retry', update_id=update_id)
                except CalendarError as error:
                    reply = str(error)
                lease = db.get_task_action_state('learning:tick') or {}
                if lease.get('until', '') > datetime.now(settings.tz).isoformat():
                    raise HTTPException(status_code=503, detail='The original edit is still running; retry this update later')
            db.process_update(update_id, lambda: reply)
    from . import study_reset, event_reset, reset_conversation
    reset_state = db.get_task_action_state(study_reset.KEY)
    if update.message and reset_conversation.candidate(source_message.text or ''):
        receipt = db.get_update(update_id)
        if receipt is None:
            reply = (reset_conversation.REMOVED if reset_conversation.removed_command(source_message.text or '') else
                     await reset_conversation.prepare(learning_calendar(),chat_id,source_message.text or '',update_id,request_date=source_message.date)
                     if settings.enable_learning_calendar else None)
            if reply is not None:
                receipt = db.process_update(update_id,lambda:reset_conversation.receipt_reply(reply))
        if receipt is not None and (receipt['delivered'] or any(m.get('reset_conversation') for m in receipt.get('messages',[]))):
            await deliver_learning_reply(chat_id,update_id,receipt)
            return {'ok':True}
    reset_command = study_reset.command_args(source_message.text or '') is not None
    if update.message and reset_command:
        receipt = db.get_update(update_id)
        if receipt is None:
            reply = (await study_reset.command(learning_calendar(), chat_id, source_message.text, update_id)
                     if settings.enable_learning_calendar else 'Learning Calendar is not enabled. Nothing changed.')
            receipt = db.process_update(update_id, lambda: reply)
        await deliver_learning_reply(chat_id, update_id, receipt)
        return {'ok': True}
    if (update.message and settings.enable_learning_calendar and
            (study_reset.looks_reset(source_message.text or '') or
             study_reset.pending_reply(reset_state, source_message.text or ''))):
        receipt = db.get_update(update_id)
        if receipt is None:
            handler = event_reset.resume if study_reset.pending_reply(reset_state,source_message.text or '') else study_reset.run
            reply = await handler(learning_calendar(), chat_id, source_message.text, update_id)
            receipt = db.process_update(update_id, lambda: reply)
        await deliver_learning_reply(chat_id, update_id, receipt)
        return {'ok': True}
    if update.callback_query and update.callback_query.data == 'assignments:refresh':
        receipt = db.get_update(update_id)
        if receipt is None:
            receipt = db.process_update(update_id, lambda: assignment_access.request_refresh(db, settings, chat_id, update_id))
        await deliver_learning_reply(chat_id, update_id, receipt)
        await telegram.answer_callback_query(update.callback_query.id)
        for message in receipt.get('messages', []):
            if message.get('assignment_refresh'):
                await assignment_access.dispatch(db, settings, telegram, message['assignment_refresh'])
        return {'ok': True}
    review_callback = re.fullmatch(r'taskreview:(open|(?:apply|cancel):[a-f0-9]{32})',
        update.callback_query.data or '') if update.callback_query else None
    if review_callback:
        receipt = db.get_update(update_id)
        if receipt is None:
            if review_callback[1] == 'open':
                action = await task_review.prepare(db, tasks, ai, settings, chat_id)
            else:
                operation, token = review_callback[1].split(':')
                action = lambda: task_review.respond(db, tasks, settings, chat_id, source_message.message_id, token, operation)
            receipt = db.process_update(update_id, action)
        await deliver_learning_reply(chat_id, update_id, receipt)
        await telegram.answer_callback_query(update.callback_query.id)
        if review_callback[1] != 'open':
            state = db.get_task_action_state(task_review.KEY + review_callback[1].split(':')[1])
            if state and state.get('chat_id') == chat_id and state.get('message_id') == source_message.message_id and state.get('status') in {'applied', 'cancelled'}:
                await delete_telegram_messages(chat_id, source_message.message_id)
        return {'ok': True}
    backward = BackwardPlanner(db, google_calendar, ai, settings)
    backward_match = re.fullmatch(r'backward:(allow|edit|cancel):([a-f0-9]{32})', update.callback_query.data or '') if update.callback_query else None
    backward_command = re.fullmatch(r'/backward(?:@[A-Za-z0-9_]+)?(?:\s+(.+))?', source_message.text or '', re.DOTALL) if update.message else None
    backward_progress = re.fullmatch(r'/backward(?:@[A-Za-z0-9_]+)?\s+progress(?:\s+#?(\d+))?', source_message.text or '') if update.message else None
    backward_session = backward.session(chat_id)
    backward_state = db.get_task_action_state('backward:plan:'+backward_session['token']) if backward_session.get('token') else None
    backward_reply = (update.message and not update.callback_query and backward_state
        and backward_state['status'] in {'clarifying', 'editing'}
        and backward_state['expires_at'] > datetime.now(settings.tz).isoformat()
        and (not source_message.reply_to_message
             or source_message.reply_to_message.message_id == backward_state.get('message_id'))
        and (not (source_message.text or '').startswith('/') or source_message.text == '/cancel'))
    if backward_match or backward_command or backward_progress or backward_reply:
        receipt = db.get_update(update_id)
        if receipt is None:
            try:
                if backward_match:
                    reply = await backward.callback(chat_id, source_message.message_id, backward_match[2], backward_match[1])
                elif backward_progress:
                    linked = db.get_task_action_state('backward:goal:'+backward_progress[1]) if backward_progress[1] else backward_session
                    reply = backward.progress(linked['token'], chat_id) if linked else 'No matching plan. Use /backward #<task-id>.'
                elif backward_reply and source_message.text in {'/cancel', '取消'}:
                    cancelled = db.mutate_task_action_state('backward:plan:'+backward_state['token'],
                        lambda old: {**old, 'status': 'cancelled'} if old['status'] in {'editing', 'clarifying'} else old)
                    reply = ('Cancelled. No tasks/events created.' if cancelled['status'] == 'cancelled'
                             else 'This plan changed. Review /backward progress; approved work is preserved.')
                else:
                    instruction = backward_command[1] if backward_command else source_message.text
                    reply = await backward.preview(chat_id, instruction, update_id) if instruction else 'Use /info backward for planning instructions.'
            except (AIError, CalendarError, ValueError):
                reply = 'Planning or Calendar availability could not be verified. No feasible plan is claimed. Retry /backward; if already approved, use Confirm schedule to recover the recorded writes.'
            receipt = db.process_update(update_id, lambda: reply)
        await deliver_learning_reply(chat_id, update_id, receipt)
        if backward_match:
            await telegram.answer_callback_query(update.callback_query.id)
        return {'ok': True}
    reminder_callback = re.fullmatch(r"reminder:(allow|cancel):([a-f0-9]{16})", update.callback_query.data or "") if update.callback_query else None
    reminder_text = (source_message.text or "").strip()
    if reminder_callback or (update.message and not source_message.reply_to_message and reminder_text.startswith("/") and reminders.matches(reminder_text)):
        receipt = db.get_update(update_id)
        if receipt is None:
            try:
                if reminder_callback:
                    reply = reminders.confirm(db, reminder_callback[2], reminder_callback[1], chat_id)
                else:
                    reply = await reminders.command(db, ai, google_calendar, settings,
                                                    reminder_text, chat_id, update_id)
            except (AIError, CalendarError):
                reply = "Reminder could not be prepared or checked for overlaps. Nothing added; please try again."
            receipt = db.process_update(update_id, lambda: reply)
        await deliver_learning_reply(chat_id, update_id, receipt)
        if reminder_callback:
            await telegram.answer_callback_query(update.callback_query.id)
        return {"ok": True}
    replan_callback = re.fullmatch(r"replan:(allow|edit|cancel|release):([a-f0-9]{32})", update.callback_query.data or "") if update.callback_query else None
    replan_session = db.get_task_action_state(calendar_replan.key(chat_id))
    replan_command = re.fullmatch(r"/replan(?:@[A-Za-z0-9_]+)?(?:\s+(.+))?", source_message.text or "", re.DOTALL) if update.message else None
    replan_edit = (not update.callback_query and update.message and replan_session
        and replan_session.get("status") == "editing" and not source_message.reply_to_message
        and replan_session.get("expires_at", "") > datetime.now(settings.tz).isoformat()
        and (not (source_message.text or "").startswith("/") or source_message.text == "/cancel"))
    replan_cancel_question = bool(update.message and replan_session and replan_session.get('ordered_sequence')
        and replan_session.get('status') == 'clarifying' and source_message.text in {'/cancel', '取消'})
    replan_cancel = bool(update.message and replan_session
        and replan_session.get('status') in {'pending','editing','clarifying','creating','partial'}
        and calendar_replan.cancel_request(source_message.text)
        and (not source_message.reply_to_message or source_message.reply_to_message.message_id in
             [replan_session.get('message_id'),*replan_session.get('preview_message_ids',[])]))
    if replan_callback or replan_command or replan_edit or replan_cancel_question or replan_cancel:
        receipt = db.get_update(update_id)
        if receipt is None:
            try:
                if not settings.enable_learning_calendar:
                    reply = "Task planning is unavailable. Nothing changed."
                elif replan_callback:
                    reply = await calendar_replan.callback(learning_calendar(), chat_id, source_message.message_id,
                                                           replan_callback[2], replan_callback[1])
                elif replan_cancel_question or replan_cancel and replan_session.get('status')=='clarifying':
                    db.mutate_task_action_state(calendar_replan.key(chat_id), lambda old:
                        {**old,'status':'cancelled'} if old and old.get('token') == replan_session['token'] and old.get('status') == 'clarifying' else old)
                    reply = 'Cancelled. Your calendar is unchanged.'
                elif replan_cancel or replan_edit and source_message.text in {"/cancel", "取消"}:
                    reply = await calendar_replan.callback(learning_calendar(), chat_id, replan_session.get("message_id"),
                                                           replan_session["token"], "cancel")
                else:
                    instruction = replan_command[1] if replan_command else source_message.text
                    from . import study_revision
                    study_edit = bool(replan_edit and replan_session.get('study_revision'))
                    from . import sequence_replan
                    ordered_edit = bool(replan_edit and replan_session.get('ordered_sequence'))
                    previewer = (sequence_replan.preview if ordered_edit or sequence_replan.looks_ordered(instruction or '') else
                                 study_revision.preview if study_edit or study_revision.is_correction(instruction or '') else calendar_replan.preview)
                    reply = (await previewer(learning_calendar(), chat_id, instruction, update_id)
                             if instruction else "Use /replan 清空今天現在到下午兩點的行程")
            except CalendarError:
                reply = "Calendar could not confirm the arrangement. Nothing further was changed. If you pressed Allow, tap it again to recover its result."
            except (AIError, ValueError):
                reply = "The scheduling request could not be parsed. No new Calendar changes were made; please retry."
            review = db.get_task_action_state(calendar_replan.key(chat_id)) or {}
            review_action = (replan_callback[1] if replan_callback else
                             'cancel' if replan_cancel or replan_cancel_question or replan_edit and source_message.text in {'/cancel', '取消'} else None)
            review_token = replan_callback[2] if replan_callback else (replan_session or {}).get('token')
            review_message_id = source_message.message_id if replan_callback else (replan_session or {}).get('message_id')
            terminal = {'allow':'done','cancel':'cancelled'}.get(review_action)
            if (terminal and review_token and review.get('token') == review_token and review.get('status') == terminal
                    and review.get('message_id') == review_message_id):
                parts=reply['messages'] if isinstance(reply,dict) else [{'text':reply}]
                cleanup=list(dict.fromkeys([*review.get('preview_message_ids', []),review_message_id]))
                reply={'messages':[{**part,**({'resolved_preview_ids':cleanup} if index==0 else {})}
                                   for index,part in enumerate(parts)]}
            receipt = db.process_update(update_id, lambda: reply)
        await deliver_learning_reply(chat_id, update_id, receipt)
        for message in receipt.get('messages', []):
            cleanup_ids = message.get('resolved_preview_ids') or message.get('cancelled_preview_ids')
            if cleanup_ids:
                await delete_telegram_messages(chat_id, *cleanup_ids)
        if update.callback_query:
            await telegram.answer_callback_query(update.callback_query.id)
        return {"ok": True}
    free_callback = re.fullmatch(r"free:(allow|cancel):([a-f0-9]{32})", update.callback_query.data or "") if update.callback_query else None
    free_source = (db.get_task_action_state(f"free:message:{chat_id}:{source_message.reply_to_message.message_id}")
                   if source_message.reply_to_message and not update.callback_query else None)
    if free_callback or (free_source and update.message and not (source_message.text or "").startswith("/")):
        receipt = db.get_update(update_id)
        if receipt is None:
            try:
                if free_callback:
                    reply = await free_booking_callback(db, google_calendar, settings, chat_id,
                        source_message.message_id, free_callback[2], free_callback[1])
                else:
                    reply = await preview_free_event(db, ai, settings, chat_id,
                        source_message.reply_to_message.message_id, source_message.text or "", update_id)
            except CalendarError:
                reply = "Calendar could not confirm the result. Tap Allow again to check; no duplicate event will be created."
            receipt = db.process_update(update_id, lambda: reply)
        if not free_callback and update.message:
            bind_booking_request(db, chat_id, source_message.message_id, receipt)
        await deliver_learning_reply(chat_id, update_id, receipt)
        if free_callback:
            current = db.get_task_action_state("free:booking:" + free_callback[2])
            if (current and current.get("chat_id") == chat_id
                    and current.get("message_id") == source_message.message_id):
                if current.get("status") == "booked":
                    await delete_telegram_messages(chat_id, source_message.message_id,
                        current.get("request_message_id"))
                elif current.get("status") in {"cancelled", "expired", "conflict"}:
                    await telegram.request("editMessageReplyMarkup", {"chat_id": chat_id,
                        "message_id": source_message.message_id, "reply_markup": {"inline_keyboard": []}})
            await telegram.answer_callback_query(update.callback_query.id)
        return {"ok": True}
    if update.callback_query and (read := re.fullmatch(r"timeout-read:([a-f0-9]{32})", update.callback_query.data or "")):
        from .feedback_timeout import acknowledge
        if source_message.message_id is not None and chat_id == settings.telegram_chat_id and source_message.chat.type == "private":
            await acknowledge(db, telegram, read[1], chat_id, source_message.message_id, datetime.now(settings.tz))
        await telegram.answer_callback_query(update.callback_query.id)
        return {"ok": True}
    if update.callback_query and (update.callback_query.data or "").startswith("learn:"):
        matched = re.fullmatch(r"learn:(refreshfeedback|completecancel|adjustbooked|pick[0-2]|reflow|reflowhours|keepbooked|recover|rtiming|rexecution|rbusy|rforgot|rload|rlarge|rirrelevant|rprivate|rwrite|ragain|rshort|rdefer|rstop|rconfirm|rback|rwindow|rbook|split|splitconfirm|day[0-9]{8}|approve|edit|earlier|later|longer|shorter|postpone|more|lots|shuffle|manual|reject|retry|done|partial|skipped|makeup):(\d+):([a-f0-9]{32})", update.callback_query.data)
        if not matched or source_message.message_id is None:
            raise HTTPException(status_code=400, detail="Invalid planning callback")
        receipt = db.get_update(update_id)
        if receipt is None:
            if not settings.enable_learning_calendar:
                reply = "Task planning is unavailable. No event was created."
            else:
                try:
                    if matched[1].startswith('pick') or matched[1] in {'reflow', 'reflowhours', 'keepbooked'}:
                        from .booked_options import select_slot
                        choice = int(matched[1][-1]) if matched[1].startswith('pick') else matched[1]
                        reply = await select_slot(learning_calendar(), chat_id, source_message.message_id,
                                                  int(matched[2]), matched[3], choice, update_id)
                    else:
                        reply = await learning_calendar().callback(matched[1], int(matched[2]), matched[3], source_message.message_id)
                except CalendarError as error:
                    reply = str(error) + " The execution plan remains saved; check /plan."
            receipt = db.process_update(update_id, lambda: reply)
        await deliver_learning_reply(chat_id, update_id, receipt)
        await telegram.answer_callback_query(update.callback_query.id)
        if settings.enable_learning_calendar:
            if matched[1] in {'rtiming', 'rexecution', 'rirrelevant', 'rprivate', 'rbusy', 'rforgot', 'rload', 'rlarge'}:
                state = learning_calendar().get(int(matched[2])) or {}
                if state.get('token') == matched[3] and state.get('recovery', {}).get('stage') != 'reason':
                    db.mutate_task_action_state(f'learning:edit-chat:{chat_id}', lambda old:
                        {} if old and old.get('token') == matched[3] and old.get('mode') == 'recovery' else old)
            # Deliver the next view before removing the card that was acted on.
            if (matched[1] != "splitconfirm" and not
                    (matched[1] in {'reflow', 'reflowhours'} and db.get_task_action_state(f'learning:edit-chat:{chat_id}'))):
                deleted = await telegram.request("deleteMessage", {
                    "chat_id": chat_id, "message_id": source_message.message_id,
                })
                if not deleted.get("ok"):
                    logger.warning("Could not remove the handled study notification")
            if matched[1] not in {'reflow', 'reflowhours', 'keepbooked'}:
                try:
                    await learning_calendar().tick()
                except CalendarError:
                    logger.warning("Study continuation proposal deferred to the scheduler")
        return {"ok": True}
    if (not update.callback_query and settings.enable_learning_calendar
            and chat_id == settings.telegram_chat_id and source_message.text
            and (not source_message.text.lstrip().startswith("/") or source_message.text.strip() == "/cancel")
            and (source_message.reply_to_message or db.get_task_action_state(f"learning:dialogue-pending:{chat_id}"))):
        from . import schedule_dialogue
        text = source_message.text.strip()
        now = datetime.now(settings.tz)
        parent = source_message.reply_to_message
        planner = learning_calendar()
        receipt = db.get_update(update_id)
        dialogue_receipt = receipt and any(m.get("learning_dialogue") for m in receipt.get("messages", []))
        context = None if receipt else schedule_dialogue.context_for(
            planner, chat_id, parent.message_id if parent else None, text, now)
        if dialogue_receipt or context:
            if not receipt:
                if update.edited_message:
                    result = "請傳送新的排程指令。編輯舊訊息不會重播操作。"
                else:
                    try:
                        result = await schedule_dialogue.reply(planner, context, text, now, update_id)
                    except CalendarError:
                        saved = planner.get(context["task_id"]) or {}
                        creating = saved.get("status") == "creating"
                        guidance = ("請回覆「繼續安排」，我會先核對原操作。" if creating else
                                    "請回覆這則訊息，再送一次你的要求。")
                        result = schedule_dialogue.response("暫時無法核對 Calendar。" + guidance,
                            {"id": context["task_id"]}, {"token": context["token"]}, now, follow=creating)
                if isinstance(result, str):
                    result = schedule_dialogue.response(result, {"id": context["task_id"]},
                                                         {"token": context["token"]}, now)
                elif not any(m.get("learning_dialogue") for m in result["messages"]):
                    result["messages"][0]["learning_dialogue"] = {
                        **context, "expires_at": (now + timedelta(minutes=15)).isoformat()
                    }
                receipt = db.process_update(update_id, lambda: result)
            await deliver_learning_reply(chat_id, update_id, receipt)
            return {"ok": True}
    study_edit = (db.get_task_action_state(f"learning:edit-message:{chat_id}:{source_message.reply_to_message.message_id}")
                  if source_message.reply_to_message else None)
    instruction = (source_message.text or "").strip()
    pending_key = f"learning:edit-chat:{chat_id}"
    pending = db.get_task_action_state(pending_key)
    if (not study_edit and pending and not source_message.reply_to_message and not update.callback_query
            and (not instruction.startswith("/") or instruction == "/cancel")):
        if pending.get("expires_at", "") > datetime.now(settings.tz).isoformat():
            study_edit = pending
    learning_rerouted=False
    from .learning_reply import new_request as new_learning_request, cancel_request as cancel_learning_request
    study_cancel=cancel_learning_request(instruction)
    from .priority_reflow import bound_request
    priority_reply = bool(study_edit and study_edit.get('priority_start') and bound_request(instruction))
    if study_edit and not priority_reply and new_learning_request(instruction) and not study_cancel:
        old_token=study_edit.get('token')
        db.mutate_task_action_state(pending_key,lambda old:{} if (old or {}).get('token')==old_token else old)
        study_edit=None
        learning_rerouted=True
    if study_edit:
        receipt = db.get_update(update_id)
        if receipt is None:
            if update.edited_message:
                reply = "Send a new reply to adjust the execution plan. Editing an old message does not replay it."
            elif study_cancel:
                planner = learning_calendar()
                state = planner.get(study_edit["task_id"])
                if study_edit.get('mode') == 'feedback':
                    if state and state.get('token') == study_edit['token'] and state.get('status') == 'awaiting_feedback':
                        planner.update(study_edit['task_id'], lambda old: {k: v for k, v in old.items() if k != 'partial_draft'} if old and old.get('token') == study_edit['token'] else old)
                    reply = '先不記錄這次進度，之後還可以回來補充。'
                elif study_edit.get('mode') == 'booked':
                    reply = 'The current booking is unchanged.'
                elif study_edit.get('mode') == 'recovery':
                    from .session_recovery import respond
                    task = tasks.get_open_by_id(study_edit['task_id'])
                    reply = respond(planner, task, study_edit['token'], 'recover', datetime.now(settings.tz)) if task else 'This task is no longer open.'
                else:
                    reply = (await planner.dated_edit_menu(study_edit["task_id"], state) if state and state["status"] == "editing"
                    and state["token"] == study_edit["token"] else "This manual adjustment has ended. Open Adjust plan on the current execution plan.")
                db.mutate_task_action_state(pending_key, lambda old: {} if (old or {}).get("token") == study_edit["token"] else old)
            else:
                try:
                    if priority_reply:
                        from .booked_options import select_slot
                        reply = await select_slot(learning_calendar(), chat_id, study_edit['prompt_message_id'],
                                                  study_edit['task_id'], study_edit['token'], 'reflow', update_id,
                                                  instruction=instruction)
                    elif study_edit.get('mode') == 'recovery':
                        from .session_recovery import respond
                        task = tasks.get_open_by_id(study_edit['task_id'])
                        reply = respond(learning_calendar(), task, study_edit['token'], 'rwrite', datetime.now(settings.tz), reason=instruction) if task else 'This task is no longer open.'
                    else:
                        reply = (learning_calendar().partial_reply(study_edit["task_id"], study_edit["token"], instruction)
                        if study_edit.get("mode") == "feedback" else
                        await learning_calendar().revise(study_edit["task_id"], study_edit["token"], instruction, update_id=update_id))
                except CalendarError as error:
                    reply = str(error)
                state = learning_calendar().get(study_edit["task_id"])
                closed = isinstance(reply,dict) and any(m.get('learning_context_closed') for m in reply.get('messages',[]))
                if not priority_reply and (closed or study_edit.get("mode") == "booked" or (study_edit.get("mode") == "recovery" and (state or {}).get("recovery", {}).get("stage") != "reason") or not state or state.get("token") != study_edit["token"] or state["status"] != ("awaiting_resolution" if study_edit.get("mode") == "recovery" else "awaiting_feedback" if study_edit.get("mode") == "feedback" else "editing")):
                    db.mutate_task_action_state(pending_key, lambda old: {} if (old or {}).get("token") == study_edit["token"] else old)
                elif not priority_reply:
                    db.mutate_task_action_state(pending_key, lambda old: {**study_edit, "task_id": study_edit["task_id"],
                        "token": study_edit["token"], "expires_at": (datetime.now(settings.tz) + timedelta(hours=2)).isoformat()})
            if study_edit.get('mode') == 'recovery' and not update.edited_message:
                state = learning_calendar().get(study_edit['task_id']) or {}
                resolved = (study_cancel or state.get('token') != study_edit['token']
                            or state.get('status') != 'awaiting_resolution'
                            or state.get('recovery', {}).get('stage') != 'reason')
                prompt_id = study_edit.get('prompt_message_id') or (
                    source_message.reply_to_message.message_id if source_message.reply_to_message else None)
                if resolved and prompt_id is not None:
                    parts = reply['messages'] if isinstance(reply, dict) else [{'text': reply}]
                    reply = {'messages': [{**part, 'resolved_learning_prompt_ids': [prompt_id]} for part in parts]}
            receipt = db.process_update(update_id, lambda: reply)
        await deliver_learning_reply(chat_id, update_id, receipt)
        if settings.enable_learning_calendar and not receipt["delivered"]:
            try:
                await learning_calendar().tick()
            except CalendarError:
                logger.warning("Revised study proposal deferred to the scheduler")
        return {"ok": True}
    # Route mail cards before generic task/study replies. Bind callbacks to the
    # actual delivered card so arbitrary mail IDs cannot be supplied by a client.
    mail = mail_workflow() if settings.enable_gmail else None
    from . import mail_search
    if update.message and mail_search.command(source_message.text or ""):
        if mail is None:
            raise HTTPException(status_code=503, detail="Mail integration is disabled")
        receipt = db.get_update(update_id)
        try:
            if receipt is None:
                action = await mail_search.prepare(mail, source_message.text or "", chat_id)
                receipt = db.process_update(update_id, action)
            await mail_search.deliver(mail, chat_id, update_id, receipt)
        except GmailError as error:
            raise HTTPException(status_code=503, detail=str(error)) from None
        return {"ok": True}
    if mail and update.message and (source_message.text or "").strip() == "/mail_next":
        receipt = db.get_update(update_id)
        if receipt is None:
            try:
                result = await mail.daily(backlog=True, request_key=str(update_id))
            except GmailError as error:
                raise HTTPException(status_code=503, detail=str(error)) from None
            reply = (f"本批仍有 {result['waiting']} 封待處理。請先封存、刪除或標為已讀，再傳 /mail_next。"
                     if result.get("waiting") else "下一批已送出。請查看上方郵件卡片。")
            receipt = db.process_update(update_id, lambda: reply)
        if not receipt["delivered"]:
            result = await telegram.send_message(chat_id, receipt["reply"])
            if not result.get("ok"):
                raise HTTPException(status_code=502, detail="Mail reply pending")
            db.mark_update_delivered(update_id)
        return {"ok": True}
    mail_binding = (mail.binding(chat_id, source_message.reply_to_message.message_id)
                    if mail and source_message.reply_to_message else None)
    mail_callback = bool(update.callback_query and (update.callback_query.data or "").startswith("mail:"))
    if mail_callback or mail_binding:
        if mail is None:
            raise HTTPException(status_code=503, detail="Mail integration is disabled")
        callback_match = (re.fullmatch(
            r"mail:(trash|task|keep|read|(?:confirm|edit|cancel|save_reply|prepare_send|send_reply|stop_send)_[a-f0-9]{8}):([A-Za-z0-9_-]{1,32})",
            update.callback_query.data or "",
        ) if mail_callback else None)
        active_binding = (mail.binding(chat_id, source_message.message_id) if mail_callback else mail_binding)
        receipt = db.get_update(update_id)
        if receipt is None:
            if update.edited_message is not None:
                action = lambda: "編輯舊訊息不會重新執行郵件動作。請傳送一則新指令。"
            elif mail_callback:
                if not callback_match or not active_binding or active_binding["mail_id"] != callback_match.group(2):
                    raise HTTPException(status_code=403, detail="Mail callback is not bound to this card")
                try:
                    action = await mail.prepare_action(callback_match.group(2), callback_match.group(1))
                except GmailError as error:
                    raise HTTPException(status_code=503, detail=str(error)) from None
            else:
                try:
                    action = await mail.prepare_action(mail_binding["mail_id"], source_message.text or "",
                        context_kind=mail_binding.get("context_kind"), context_version=mail_binding.get("context_version"))
                except GmailError as error:
                    raise HTTPException(status_code=503, detail=str(error)) from None
            receipt = db.process_update(update_id, action)
        if receipt["reply"] in {"已移到垃圾桶。", "已標為已讀。"} or receipt["reply"].startswith("已封存，可在 Gmail 所有郵件找到"):
            card_id = source_message.message_id if mail_callback else source_message.reply_to_message.message_id
            await delete_telegram_messages(chat_id, card_id)
        is_proposal = receipt["reply"].startswith("新增這個郵件任務？\n\n")
        is_edit = receipt["reply"] == "請回覆修改後的任務標題。"
        is_correspondence = receipt["reply"].startswith(("回覆草稿\n", "郵件追蹤\n", "聯絡人\n", "會面協調\n", "郵件附件\n", "郵件活動\n"))
        event_resolved = bool((receipt.get("messages") or [{}])[0].get("mail_event_resolved"))
        task_resolved = (event_resolved or receipt["reply"] == "郵件任務已新增。" or receipt["reply"].startswith("Added task #")
                         or receipt["reply"] == "這封郵件已有任務，未重複新增。"
                         or receipt["reply"].startswith("This email already has task #"))
        callback_action = callback_match.group(1) if callback_match else None
        active_card_id = (source_message.message_id if mail_callback
                          else source_message.reply_to_message.message_id)
        origin_card_id = (active_binding or {}).get("origin_message_id")
        if callback_action == "task" and origin_card_id is None:
            origin_card_id = active_card_id
        event_cancelled = bool((receipt.get("messages") or [{}])[0].get("mail_event_cancelled"))
        if event_cancelled and origin_card_id and origin_card_id != active_card_id:
            await delete_telegram_messages(chat_id, active_card_id)
        if task_resolved:
            await delete_telegram_messages(chat_id, origin_card_id or active_card_id, active_card_id)
        elif callback_action and callback_action.startswith(("edit_", "cancel_")):
            await delete_telegram_messages(chat_id, active_card_id)
        elif is_proposal and not mail_callback and origin_card_id is not None:
            # The edited title has replaced the force-reply prompt.
            await delete_telegram_messages(chat_id, active_card_id)
        if not receipt["delivered"]:
            if receipt["reply"] != "已移到垃圾桶。":
                markup = None
                identifier = active_binding["mail_id"]
                context = (receipt.get("messages") or [{}])[0].get("mail_context") or {}
                question_kind = context.get("kind") if context.get("kind") in {"reply", "meeting", "task_event"} else None
                question_version = context.get("version") if question_kind else None
                question_current = None
                if question_kind:
                    question_current = mail.get(question_kind + ":" + identifier) or {}
                if is_proposal:
                    import hashlib
                    title = receipt["reply"].split("\n\n", 1)[1]
                    token = hashlib.sha256(title.encode()).hexdigest()[:8]
                    markup = {"inline_keyboard": [[{"text": label, "callback_data": f"mail:{action}_{token}:{identifier}"}
                              for label, action in (("確認", "confirm"), ("修改", "edit"), ("取消", "cancel"))]]}
                elif is_edit:
                    markup = {"force_reply": True, "input_field_placeholder": "任務標題"}
                elif question_kind and question_current.get("version") == question_version:
                    markup = {"force_reply": True, "input_field_placeholder": "補充資料或回覆取消"}
                elif is_correspondence and len(identifier) <= 32:
                    actions = (receipt.get("messages") or [{}])[0].get("mail_actions") or []
                    labels = {"save_reply": "Gmail 草稿", "prepare_send": "寄送準備", "send_reply": "確認寄送", "stop_send": "取消寄送"}
                    buttons = [{"text": labels[item["kind"]], "callback_data": f"mail:{item['kind']}_{item['token']}:{identifier}"}
                               for item in actions if item.get("kind") in labels and re.fullmatch(r"[a-f0-9]{8}", item.get("token", ""))]
                    if buttons:
                        markup = {"inline_keyboard": [buttons]}
                response_text = receipt["reply"]
                if question_kind and question_current.get("version") != question_version:
                    response_text = "補充提示已過期，請使用最新提示；沒有重新執行原操作。"
                terminal = event_resolved or event_cancelled or receipt["reply"] in {"郵件任務已新增。", "這封郵件已有任務，未重複新增。",
                    "已取消，沒有新增郵件任務。", "已標為已讀。",
                    "已保留，之後不會自動過濾這封信；若已在垃圾桶，請在 Gmail 還原。",
                    "已封存，可在 Gmail 所有郵件找到；本批完成後傳 /mail_next。"}
                send_options = {'requires_response': False} if terminal else {}
                message = (receipt.get("messages") or [{}])[0]
                send_options.update({key: message[key] for key in ("parse_mode", "delete_after_seconds") if key in message})
                result = await telegram.send_message(chat_id, response_text, reply_markup=markup, **send_options)
                if not result.get("ok"):
                    raise HTTPException(status_code=502, detail="Mail action reply pending")
                if is_proposal or is_edit or is_correspondence:
                    message_id = result.get("result", {}).get("message_id")
                    if not message_id:
                        raise HTTPException(status_code=502, detail="Mail task prompt ID missing")
                    binding = {"mail_id": identifier}
                    if question_kind:
                        binding.update(context_kind=question_kind, context_version=question_version)
                    else:
                        review_tokens = {item.get("token") for item in ((receipt.get("messages") or [{}])[0].get("mail_actions") or [])
                                         if item.get("kind") == "save_reply" and re.fullmatch(r"[a-f0-9]{8}", item.get("token", ""))}
                        if len(review_tokens) == 1:
                            binding.update(context_kind="reply", context_version=review_tokens.pop())
                    if origin_card_id is not None:
                        binding["origin_message_id"] = origin_card_id
                    mail.patch(f"telegram:{chat_id}:{message_id}", **binding)
            if receipt.get("messages"):
                db.mark_update_message_delivered(update_id, 1)
            else:
                db.mark_update_delivered(update_id)
        if update.callback_query:
            result = await telegram.answer_callback_query(update.callback_query.id)
            if not result.get("ok"):
                raise HTTPException(status_code=502, detail="Mail callback acknowledgement pending")
        legacy = mail.get(f"notice:{update_id}") or {}
        if legacy.get('message_id') and not legacy.get('deleted') and not legacy.get('expiry_migrated'):
            await telegram.track_delivery({'ok': True, 'result': {'message_id': legacy['message_id']}},
                chat_id, requires_reply=False, deadline=legacy['delete_at'])
            mail.patch(f"notice:{update_id}", expiry_migrated=True)
        return {"ok": True}
    from .mail_correspondence import requires_mail_context
    if update.message and requires_mail_context(source_message.text or ""):
        receipt = db.get_update(update_id) or db.process_update(update_id, lambda:
            "請先回覆要處理的 Gmail 郵件卡片，讓我確認郵件串與對象。尚未建立任務、草稿或聯絡人。")
        if not receipt["delivered"]:
            result = await telegram.send_message(chat_id, receipt["reply"])
            if not result.get("ok"):
                raise HTTPException(status_code=502, detail="Mail context clarification pending")
            db.mark_update_delivered(update_id)
        return {"ok": True}
    receipt = db.get_update(update_id)
    plan_callback = False
    if update.callback_query:
        if receipt is None:
            data = update.callback_query.data
            if data and re.fullmatch(r"chabit:[a-f0-9]{16}:[01]:(?:accept|skip)", data):
                action = lambda: course_habits.respond(db, data, chat_id, source_message.message_id, datetime.now(settings.tz))
            elif data and re.fullmatch(r"image:\d+:\d+", data):
                from .image_deadlines import confirm_photo
                action = lambda: confirm_photo(db, tasks, data, chat_id, datetime.now(settings.tz))
            elif data and (clear_match:=re.fullmatch(r'clear:(confirm|cancel)(?::([a-f0-9]{32}))?',data)):
                from .clear_confirmation import respond
                action=lambda:respond(db,chat_id,clear_match[1],clear_match[2],datetime.now(settings.tz),clear_tasks_reply)
            elif data and re.fullmatch(r"edit:(?:retry|cancel):\d+", data):
                action = await prepare_pending_edit(data)
            elif data and re.fullmatch(r"task:undo:[a-f0-9]{32}", data):
                action = prepare_undo(data.rsplit(":", 1)[1])
            elif data and re.fullmatch(r"task:edit:\d+", data):
                selected = tasks.get_open_by_id(int(data.rsplit(":", 1)[1]))
                if selected is None:
                    action = lambda: "That task is no longer open. Use /tasks to select another."
                else:
                    card = task_card(selected, "Send the changes you want applied.\n\n" +
                                     "\n".join(format_task_block(selected, settings.tz)))
                    card["reply_markup"] = {"force_reply": True, "selective": True}
                    action = lambda: message_bundle(card)
            elif data and re.fullmatch(r"task:plan:\d+", data):
                selected = tasks.get_open_by_id(int(data.rsplit(":", 1)[1]))
                if selected is None:
                    action = lambda: "That task is no longer open. Use /tasks to select another."
                elif not settings.enable_learning_calendar:
                    action = lambda: "Task planning is unavailable. No calendar event was created."
                else:
                    plan_callback = True
                    action = lambda task_id=selected["id"]: learning_calendar().request_proposal(
                        task_id, immediate=True)
            elif data and re.fullmatch(r"planview:(summary|all|scheduled):[0-9]{1,6}", data):
                from .plan_overview import view
                _, section, page = data.split(":")
                action = lambda: message_bundle(view(learning_calendar(), section, int(page)))
            elif data == "help:index":
                action = lambda: message_bundle({
                    "text": HELP_TEXT,
                    "parse_mode": "HTML",
                    "reply_markup": HELP_KEYBOARD,
                })
            elif data and re.fullmatch(r"help:(?:tasks|study|backward|assignments)", data):
                section = data.split(":", 1)[1]
                action = lambda section=section: message_bundle({
                    "text": HELP_SECTIONS[section],
                    "parse_mode": "HTML",
                    "reply_markup": HELP_BACK_KEYBOARD,
                })
            else:
                action = lambda: "That action is no longer available. Nothing changed."
            receipt = db.process_update(update_id, action)
    else:
        text = (source_message.text or "").strip()
        if not text and not source_message.photo:
            return {"ok": True}
        if receipt is None:
            # Network work happens before acquiring the persistence transaction.
            bound_task = (db.task_for_message(chat_id, source_message.reply_to_message.message_id)
                          if source_message.reply_to_message is not None else None)
            if update.edited_message is not None:
                action = lambda: (
                    "Editing a sent message does not replay its command. Nothing changed. "
                    "Send /edit 1 your changes as a new message, or use /tasks → Edit."
                )
            elif source_message.photo:
                from .image_deadlines import prepare_photo
                from .image_events import prepare_event_photo, requests_calendar_event
                photo = max(source_message.photo, key=lambda item: item.width * item.height)
                caption = source_message.caption or ""
                now = datetime.now(settings.tz)
                if requests_calendar_event(caption):
                    proposal = await prepare_event_photo(db, ai, telegram, settings, photo, caption, update_id, chat_id, now)
                else:
                    proposal = await prepare_photo(ai, telegram, tasks, photo, caption, update_id, chat_id, now)
                action = lambda: proposal
            elif learning_rerouted:
                action = await prepare_message(text,update_id=update_id,chat_id=chat_id,**request_context)
            elif bound_task is not None:
                from .feedback_timeout import hold_reply
                holds = hold_reply(learning_calendar(), bound_task, source_message.reply_to_message.message_id,
                                   datetime.now(settings.tz))
                instruction = re.sub(r"^/edit\s*", "", text, flags=re.IGNORECASE).strip()
                if holds is False:
                    action = lambda: "這則進度詢問已結束。請從 /plan 查看目前安排。"
                elif re.match(r"^/edit(?:\s|$)", text, re.IGNORECASE):
                    action = await prepare_message(f"/edit #{bound_task} {instruction}", update_id=update_id)
                else:
                    action = await prepare_message(text, update_id=update_id, chat_id=chat_id, bound_task_id=bound_task, **request_context)
            elif source_message.reply_to_message is not None and (agenda := db.get_task_action_state(
                    f'agenda:message:{chat_id}:{source_message.reply_to_message.message_id}')):
                import sys
                action = await agenda_context.prepare(sys.modules[__name__], agenda, text,
                                                      chat_id=chat_id, update_id=update_id)
            elif source_message.reply_to_message is not None:
                if source_message.message_id is None:
                    raise HTTPException(status_code=422, detail="Reply message id is required")
                received_at = datetime.now(settings.tz)
                received_date = received_at.date()
                habit_action = await course_habits.prepare_reply(
                    db, ai, source_message.reply_to_message.message_id, text,
                    message_id=source_message.message_id, local_date=received_date)
                action = habit_action or (lambda: db.record_course_reply(
                    source_message.reply_to_message.message_id, source_message.message_id, text,
                    local_date=received_date,
                ))
            else:
                action = await prepare_message(text, update_id=update_id, chat_id=chat_id, **request_context)
            receipt = db.process_update(update_id, action)
    if update.message:
        bind_booking_request(db, chat_id, source_message.message_id, receipt)
    help_callback = (
        update.callback_query is not None
        and re.fullmatch(
            r"help:(?:index|tasks|study|backward|assignments)",
            update.callback_query.data or "",
        )
    )
    if not receipt["delivered"] and help_callback:
        if source_message.message_id is None:
            raise HTTPException(status_code=422, detail="Help message id is required")
        message = (receipt.get("messages") or [{
            "text": receipt["reply"],
            "parse_mode": _legacy_parse_mode(receipt["reply"]),
        }])[0]
        payload = {
            "chat_id": chat_id,
            "message_id": source_message.message_id,
            "text": message["text"],
            "parse_mode": message.get("parse_mode"),
            "reply_markup": message.get("reply_markup"),
        }
        result = await telegram.request("editMessageText", payload)
        if (
            not result.get("ok")
            and "message is not modified" not in str(result.get("description", "")).lower()
        ):
            raise HTTPException(status_code=502, detail="Help display update failed")
        if receipt.get("messages"):
            db.mark_update_message_delivered(update_id, 1)
        else:
            db.mark_update_delivered(update_id)
    elif not receipt["delivered"] and (receipt.get("reply") == PROGRESS_COMPLETED_ACK or any(
        message.get("text") == PROGRESS_COMPLETED_ACK or any(message.get(key) for key in ("backward_plan", "learning_edit", "learning_menu", "learning_proposal", "learning_recovery"))
        for message in receipt.get("messages", [])
    )):
        await deliver_learning_reply(chat_id, update_id, receipt)
    elif not receipt["delivered"]:
        messages = receipt.get("messages") or [{
            "text": receipt["reply"],
            "parse_mode": _legacy_parse_mode(receipt["reply"]),
            "reply_markup": CLEAR_KEYBOARD if receipt["reply"] == CLEAR_CONFIRM_TEXT else None,
        }]
        delivered_count = receipt.get("delivered_count", 0)
        for index, message in enumerate(messages[delivered_count:], start=delivered_count + 1):
            if expiry := message.get("course_card_expiry"):
                await telegram.track_delivery(
                    {"ok": True, "result": {"message_id": expiry["message_id"]}},
                    chat_id, requires_reply=False, deadline=expiry["deadline"],
                )
            send_options = {"parse_mode": message.get("parse_mode")}
            if message.get("reply_markup"):
                send_options["reply_markup"] = message["reply_markup"]
            send_options.update({k:message[k] for k in ('requires_response','delete_after_seconds') if k in message})
            reply_text = await completion_reply_text(message, send_options)
            result = await telegram.send_message(chat_id, reply_text, **send_options)
            if not result.get("ok"):
                raise HTTPException(status_code=502, detail="Telegram reply failed; waiting for retry")
            sent_id = result.get("result", {}).get("message_id")
            if sent_id is not None:
                if message.get("planning_task_ids"):
                    from .planning_notices import bind
                    bind(learning_calendar(), chat_id, sent_id, message["planning_task_ids"])
                agenda_context.bind(db, chat_id, sent_id, message)
                task_review.bind(db, chat_id, sent_id, message)
                bind_free_message(db, chat_id, sent_id, message)
                calendar_replan.bind(db, chat_id, sent_id, message)
                BackwardPlanner(db, google_calendar, ai, settings).bind(chat_id, sent_id, message)
            if message.get("task_id") is not None and sent_id is not None:
                db.bind_task_message(chat_id, sent_id, message["task_id"])
            if receipt.get("messages"):
                db.mark_update_message_delivered(update_id, index)
            else:
                db.mark_update_delivered(update_id)
    if update.callback_query:
        if (update.callback_query.data or "").startswith("edit:") and source_message.message_id is not None:
            await telegram.request("editMessageReplyMarkup", {
                "chat_id": chat_id,
                "message_id": source_message.message_id,
                "reply_markup": {"inline_keyboard": []},
            })
        result = await telegram.answer_callback_query(update.callback_query.id)
        if not result.get("ok"):
            raise HTTPException(status_code=502, detail="Telegram callback acknowledgement failed")
        if plan_callback and settings.enable_learning_calendar:
            try:
                await learning_calendar().tick(force_proposal=True)
            except CalendarError:
                logger.warning("Deadline study proposal deferred; check /plan or the next scheduler tick")
    for message in receipt.get('messages', []):
        if message.get('assignment_refresh'):
            await assignment_access.dispatch(db, settings, telegram, message['assignment_refresh'])
    if settings.enable_learning_calendar and update.message and (
        any(m.get("planning_requested") or m.get("task_created") for m in receipt.get("messages", [])) or
        receipt.get("reply", "").startswith("<b>Task created</b>") or (source_message.text or "").startswith(("/plan ", "/planedit ", "/taskupdate ", "/studyfeedback "))
    ):
        try:
            await learning_calendar().tick(force_proposal=any(m.get("planning_requested") for m in receipt.get("messages", [])))
        except CalendarError:
            logger.warning("Learning calendar proposal deferred; check /plan or the next scheduler tick")
    return {"ok": True}


def _legacy_parse_mode(reply: str) -> str | None:
    return "HTML" if (
        reply == HELP_TEXT or "<b>Tasks</b>" in reply or reply.startswith(("Completed:", "Completed ", "完成了「"))
        or reply.startswith("<b>")
    ) else None


async def prepare_pending_edit(data: str) -> Callable[[], str | dict]:
    match = re.fullmatch(r"edit:(retry|cancel):(\d+)", data)
    if not match:
        return lambda: "That saved edit is no longer available."
    action_name, pending_id_text = match.groups()
    pending_id = int(pending_id_text)
    pending = db.get_pending_task_edit(pending_id)
    if pending is None:
        return lambda: "That saved edit is no longer available. Nothing changed."
    position = int(pending["position"])
    if action_name == "cancel":
        def cancel() -> str:
            db.delete_pending_task_edit(pending_id)
            return f"Understood. The saved edit for Task {position} was cancelled; the task is unchanged."
        return cancel

    current_items = tasks.list_open()
    current = next((item for item in current_items if item["id"] == pending["task_id"]), None)
    if current is None:
        def stale() -> str:
            db.delete_pending_task_edit(pending_id)
            return "The target task is no longer open. I cancelled the saved command."
        return stale
    current_position = next(
        index for index, item in enumerate(current_items, start=1) if item["id"] == current["id"]
    )
    try:
        deterministic = parse_deterministic_edit(current, pending["instruction"])
    except ValueError as error:
        return lambda reply=str(error): reply
    tag_alias = deterministic.tag_alias if deterministic else None
    if deterministic:
        parsed = deterministic.task
    else:
        try:
            parsed = await ai.edit(current, pending["instruction"])
        except AIError as error:
            reason = escape(str(error))
            return lambda reason=reason: message_bundle({
                "text": (
                    f"<b>第 {current_position} 項任務剛剛沒能更新</b>\n"
                    f"{reason}\nTask {current_position} is unchanged. "
                    "The command remains saved; use the button below when you are ready to retry."
                ),
                "parse_mode": "HTML",
                "reply_markup": pending_edit_keyboard(pending_id, current_position),
            })
        except ValueError as error:
            return lambda reply=str(error): reply

    def retry() -> dict:
        before = tasks.list_open(for_display=True)
        aliases = tasks.project_aliases()
        if edit_conflict(before, current):
            return message_bundle({"text": "This task changed while the edit was being prepared. "
                                   "Nothing was applied. Retry the saved edit to use the latest values.",
                                   "reply_markup": pending_edit_keyboard(pending_id, current_position)})
        task = tasks.edit_with_undo(current["id"], parsed.title, parsed.due_at, parsed.project, parsed.timing, tag_alias)
        if task is None:
            db.delete_pending_task_edit(pending_id)
            return message_bundle({
                "text": "The target task is no longer open. Nothing was applied.",
                "parse_mode": None,
            })
        db.delete_pending_task_edit(pending_id)
        return message_bundle(
            {
                "text": format_update_summary(
                    current_position, current, task, tag_alias=tag_alias, aliases=aliases
                ),
                "parse_mode": "HTML",
                "task_id": task["id"],
                "reply_markup": edited_task_keyboard(task),
            },
            {
                "text": format_updated_tasks(before, task, aliases=aliases, tag_alias=tag_alias),
                "parse_mode": "HTML",
            },
        )
    return retry


def edited_task_keyboard(task):
    keyboard = task_edit_keyboard([task])
    if task.get("undo_token"):
        keyboard["inline_keyboard"].append([{
            "text": "Undo this edit", "callback_data": f"task:undo:{task['undo_token']}",
        }])
    return keyboard


def prepare_undo(token=None):
    def undo():
        before = tasks.list_open(for_display=True)
        aliases = tasks.project_aliases()
        try:
            restored = db.undo_task_edit(token)
        except UndoConflict as error:
            return str(error)
        for key, alias in restored.pop("restored_aliases").items():
            if alias is None:
                aliases.pop(key, None)
            else:
                aliases[key] = alias
        return message_bundle(
            task_card(restored, "已恢復修改前的內容\n" + "\n".join(format_task_block(restored, settings.tz, project_aliases=aliases))),
            {"text": format_updated_tasks(before, restored, aliases=aliases), "parse_mode": "HTML"},
        )
    return undo


async def handle_message(text: str) -> str:
    output = (await prepare_message(text))()
    if isinstance(output, str):
        return output
    return "\n\n".join(message["text"] for message in output["messages"])


async def prepare_message(text: str, *, update_id: int | None = None, chat_id: int | None = None,
                          bound_task_id: int | None = None, create_only: bool = False, request_date: int | None = None) -> Callable[[], str | dict]:
    """Resolve external input first; the returned action performs no async work."""
    normalized = text.strip()
    if re.match(r'^/coursehabit(?:@[A-Za-z0-9_]+)?(?:\s|$)', normalized):
        return lambda: course_habits.command(db, normalized)
    if not create_only and (social_reply := conversational_reply(normalized)) is not None:
        return lambda: social_reply
    if create_only:
        try:
            parsed = await ai.parse_many(normalized)
        except (AIError, ValueError) as error:
            return lambda reply=str(error): reply
        parsed = task_review.defer_inferred_course_tags(parsed, normalized)
        return prepare_created_tasks(parsed, chat_id=chat_id)
    normalized = re.sub(r"^(/[A-Za-z_]+)@[A-Za-z0-9_]+(?=\s|$)", r"\1", normalized)
    if normalized.casefold() == "/replan_unreported":
        if chat_id is None or chat_id != settings.telegram_chat_id or update_id is None:
            return lambda: "請在已連接的 Telegram 私人對話使用 /replan_unreported。"
        if not settings.enable_learning_calendar:
            return lambda: "尚未啟用行事曆排程。"
        from .feedback_timeout import replan_unreported
        result = await replan_unreported(learning_calendar(), datetime.now(settings.tz), update_id=update_id)
        return lambda: result
    from . import study_reset, reset_conversation
    if reset_conversation.removed_command(normalized):
        return lambda: reset_conversation.REMOVED
    if chat_id is not None and update_id is not None and settings.enable_learning_calendar and reset_conversation.candidate(normalized):
        reply = await reset_conversation.prepare(learning_calendar(),chat_id,normalized,update_id,request_date=request_date)
        if reply is not None:
            return lambda:reply
    if study_reset.command_args(normalized) is not None:
        if chat_id is None or update_id is None:
            return lambda: '請在已連接的 Telegram 對話使用活動重建指令。'
        if not settings.enable_learning_calendar:
            return lambda: 'Learning Calendar is not enabled. Nothing changed.'
        reply = await study_reset.command(learning_calendar(), chat_id, normalized, update_id)
        return lambda: reply
    assignment_query = re.fullmatch(r'/assignments(?:\s+([a-z-]+))?(?:\s+([1-9][0-9]{0,5}))?', normalized)
    if assignment_query:
        course, page = assignment_query[1], int(assignment_query[2] or 1)
        if course and course not in assignment_access.COURSES:
            return lambda: '請使用目前課程代號，或直接說「資安課還有作業嗎？」。'
        return lambda: assignment_access.query(db, settings, course=course, page=page)
    if normalized == '/refreshassignments':
        return lambda: assignment_access.request_refresh(db, settings, chat_id, update_id)
    if bound_task_id is not None and not normalized.startswith("/"):
        import sys
        from .intents import prepare
        return await prepare(sys.modules[__name__], normalized, update_id=update_id,
                             chat_id=chat_id, bound_task_id=bound_task_id,**({'request_date':request_date} if request_date is not None else {}))
    if not normalized.startswith("/") and (re.fullmatch(
            r"(?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2})\s+\d{1,2}:\d{2}(?:\s+\d{1,3}(?:\s*(?:minutes|min|分鐘))?)?", normalized, re.IGNORECASE)
            or study_window(normalized, datetime.now(settings.tz), settings.learning_minutes)):
        return lambda: "Open Adjust plan → Set manually on the current execution plan, then send this date/time again. No task was created."
    report_match = re.fullmatch(r'/(brief|week|time)(?:@[A-Za-z0-9_]+)?', normalized, re.IGNORECASE)
    if report_match:
        from .executive_reports import report
        try:
            messages = await report(report_match[1].lower(), db, google_calendar, settings)
        except CalendarError:
            return lambda: 'Calendar data is unavailable or incomplete. No report or changes were made.'
        return lambda: message_bundle(*messages)
    if re.fullmatch(r"/free(?:@[A-Za-z0-9_]+)?", normalized, re.IGNORECASE):
        try:
            offer = await free_slot_offer(db, google_calendar, settings)
        except CalendarError:
            return lambda: "現在查不到行事曆的空檔，晚點可以再試 /free"
        return lambda: message_bundle(offer)
    if re.fullmatch(r"/(?:today|tomorrow)(?:@[A-Za-z0-9_]+)?", normalized, re.IGNORECASE):
        command = normalized.split("@")[0].lower()
        label = "今天" if command == "/today" else "明天"
        try:
            from .evening_agenda import agenda_messages
            messages = await agenda_messages(google_calendar, settings, day_offset=0 if command == "/today" else 1, db=db)
        except CalendarError:
            return lambda: f"剛剛沒能讀取{label}的行程，晚點可以再試 {command}"
        return lambda: message_bundle(*messages)
    schedule_question = re.fullmatch(
        r"(?:我)?(?:這|下)?(?:星期|週|周)([一二三四五六日天])(?:的)?(早上|上午|下午|晚上)?(?:有事嗎|有空嗎|有什麼(?:事|安排|行程)|有行程嗎)[？?]?",
        normalized,
    )
    if schedule_question:
        from .evening_agenda import window_agenda_messages
        now = datetime.now(settings.tz)
        weekday = "一二三四五六日".index(schedule_question[1].replace("天", "日"))
        offset = (weekday - now.weekday()) % 7
        if normalized.lstrip("我").startswith("下"):
            offset = 7 - now.weekday() + weekday
        day = now.date() + timedelta(days=offset)
        hours = {"早上": (6, 12), "上午": (6, 12), "下午": (12, 18), "晚上": (18, 24)}
        begin, end = hours.get(schedule_question[2], (0, 24))
        start = datetime.combine(day, datetime.min.time(), settings.tz) + timedelta(hours=begin)
        stop = datetime.combine(day, datetime.min.time(), settings.tz) + timedelta(hours=end)
        try:
            await google_calendar.verify_owner()
            events = await google_calendar.agenda(start, stop)
        except CalendarError:
            return lambda: "目前無法讀取行事曆，尚不能確認這段時間是否有安排。沒有建立任務。"
        messages = window_agenda_messages(events, start, stop, settings.tz, db=db)
        return lambda: message_bundle(*messages)
    if not normalized.startswith("/"):
        import sys
        from .intents import prepare
        return await prepare(sys.modules[__name__], normalized, update_id=update_id,
                             chat_id=chat_id, bound_task_id=bound_task_id,**({'request_date':request_date} if request_date is not None else {}))
    plan_edit = re.fullmatch(r"/planedit\s+(\d+)\s+(.+)", normalized, re.DOTALL)
    if plan_edit:
        state = learning_calendar().get(int(plan_edit[1]))
        if not state:
            return lambda: "No execution plan matches that task. Use /plan."
        try:
            reply = await learning_calendar().revise(int(plan_edit[1]), state["token"], plan_edit[2], update_id=update_id)
        except CalendarError as error:
            reply = str(error)
        return lambda: reply
    if normalized == "/plan":
        def plan_status():
            from .plan_overview import view
            return message_bundle(view(learning_calendar()))
        return plan_status
    replan = re.fullmatch(r"/plan\s+#?(\d+)", normalized)
    if replan:
        task_id = int(replan[1])
        def request_plan():
            if not settings.enable_learning_calendar:
                return "Task planning is unavailable."
            if tasks.get_open_by_id(task_id) is None:
                return "That task is not open. Use /tasks."
            return learning_calendar().request_proposal(task_id)
        return request_plan
    feedback = re.fullmatch(r"/(?:taskupdate|studyfeedback)\s+(\d+)\s+(\d+)\s+(done|partial|skipped)(?:\s+(.+))?", normalized, re.DOTALL)
    if feedback:
        task = tasks.get_open_by_id(int(feedback[1]))
        if not task:
            return lambda: "No open work session matches that task."
        return await learning_calendar().prepare_feedback(task, feedback[3], int(feedback[2]), feedback[4] or "")
    command = normalized[1:].strip() if normalized.startswith("/") else None
    if command is not None and (command == 'announcements' or command.startswith('announcements ')):
        from .announcement_commands import announcements_query
        return lambda: announcements_query(db, command)
    if command is not None and (command == 'announcement' or command.startswith('announcement ')):
        from .announcement_commands import announcement_query
        return lambda: announcement_query(db, command)
    if command is not None and (command == 'classday' or command.startswith('classday ')):
        from .course_day_commands import classday_action, save_classday_action
        parts = command.split()
        if command == 'classday' or (len(parts) == 4 and parts[-1] in {'class', 'off', 'auto'}):
            return classday_action(db, command)
        try:
            record = await ai.parse_classday(command.removeprefix('classday').strip(), datetime.now(settings.tz))
        except (AIError, ValueError) as error:
            return lambda reply=str(error): reply
        return save_classday_action(db, record)
    if command == "info":
        return lambda: message_bundle({
            "text": HELP_TEXT,
            "parse_mode": "HTML",
            "reply_markup": HELP_KEYBOARD,
        })
    if command is not None and (command == "calendar" or command.startswith("calendar ")):
        from .calendar_overrides import CalendarOverrides, apply_calendar_override, render_calendar_overrides
        suffix = command.removeprefix("calendar").strip()
        if not suffix:
            return lambda: message_bundle({
                "text": render_calendar_overrides(CalendarOverrides.from_record(db.get_calendar_overrides())),
                "parse_mode": "HTML",
            })
        try:
            apply_calendar_override(CalendarOverrides(), suffix)
        except ValueError as error:
            return lambda reply=str(error): reply
        def update_calendar():
            current = CalendarOverrides.from_record(db.get_calendar_overrides())
            updated = apply_calendar_override(current, suffix)
            db.save_calendar_overrides(updated.to_record())
            return message_bundle({"text": "掃描校曆已更新。\n\n" + render_calendar_overrides(updated),
                                   "parse_mode": "HTML"})
        return update_calendar
    help_section = re.fullmatch(r"info(?:@[A-Za-z0-9_]+)?\s+(tasks|study|planning|backward|assignments)", command or "", re.IGNORECASE)
    if help_section:
        section = help_section.group(1).lower()
        if section == "planning":
            section = "study"
        return lambda: message_bundle({
            "text": HELP_SECTIONS[section],
            "parse_mode": "HTML",
            "reply_markup": HELP_BACK_KEYBOARD,
        })
    if command == "ai_usage":
        def usage_report() -> str:
            now = datetime.now(settings.tz)
            return format_ai_usage(ai_usage.report(now), now.date().isoformat())
        return usage_report
    if command == 'reviewtasks':
        return await task_review.prepare(db, tasks, ai, settings, chat_id)
    if command in {"start", "task", "tasks"}:
        def list_tasks() -> dict:
            items = tasks.list_open(for_display=True)
            message = {"text": task_list_text(items), "parse_mode": "HTML"}
            if items:
                message["reply_markup"] = task_review.OPEN_KEYBOARD
            if command == "task":
                message["delete_after_seconds"] = 30
            return message_bundle(message)
        return list_tasks
    pin = re.fullmatch(r"(pin|unpin)\s+#(\d+)", command or "")
    if pin:
        from .task_calendar_visibility import PINS_KEY
        task_id = int(pin[2])

        def set_pin():
            task = db.get_task(task_id)
            if not task or task["status"] != "open":
                return "找不到這項未完成任務"

            def update(old):
                pins = dict(old or {})
                if pin[1] == "pin":
                    pins[str(task_id)] = True
                else:
                    pins.pop(str(task_id), None)
                return pins

            db.mutate_task_action_state(PINS_KEY, update)
            return "這項任務會固定顯示在清單中" if pin[1] == "pin" else "這項任務已恢復依日期顯示"

        return set_pin
    if command == "undo":
        return prepare_undo()
    if command == "clear":
        if chat_id is None or update_id is None:
            return lambda: CLEAR_CONFIRM_TEXT
        from .clear_confirmation import preview
        return lambda:preview(db,chat_id,update_id,datetime.now(settings.tz),CLEAR_CONFIRM_TEXT)
    if command == "done":
        return lambda: "要完成哪一項？直接說任務名稱，或回覆任務卡說「完成了」。\n\n" + task_list_text()
    completed = re.fullmatch(r"done\s+(\d+(?:\s+\d+)*)", command or "", re.IGNORECASE)
    if completed:
        positions = list(dict.fromkeys(map(int, completed.group(1).split())))

        def complete() -> str:
            before = tasks.list_open(for_display=True)
            aliases = tasks.project_aliases()
            current_list = lambda: format_tasks(before, settings.tz, project_aliases=aliases)
            invalid = next((position for position in positions if not 1 <= position <= len(before)), None)
            if invalid is not None:
                return f"找不到第 {invalid} 項任務\n\n{current_list()}"

            selected = [before[position - 1] for position in positions]
            task_ids = {task["id"] for task in selected}
            if not tasks.complete_many([task["id"] for task in selected]):
                return "待辦清單剛更新了，可以用 /tasks 確認編號再試"
            remaining = [task for task in before if task["id"] not in task_ids]
            summary = "\n".join(f"完成了「{escape(task['title'])}」" for task in selected)
            return f"{summary}\n\n{format_tasks(remaining, settings.tz, project_aliases=aliases)}"

        return complete
    edited = re.fullmatch(r"edit\s+(#?\d+)\s+(.+)", command or "", re.IGNORECASE | re.DOTALL)
    if edited:
        reference = edited.group(1)
        position = int(reference.lstrip("#"))
        items = tasks.list_open()
        if reference.startswith("#"):
            current = next((item for item in items if item["id"] == position), None)
        else:
            current = items[position - 1] if 1 <= position <= len(items) else None
        if current is None:
            return lambda: f"找不到任務 {reference}\n\n{task_list_text()}"
        if reference.startswith("#"):
            position = next(i for i, item in enumerate(items, 1) if item["id"] == current["id"])
        instruction = edited.group(2).strip()
        try:
            deterministic = parse_deterministic_edit(current, instruction)
        except ValueError as error:
            return lambda reply=str(error): reply
        tag_alias = deterministic.tag_alias if deterministic else None
        if deterministic:
            parsed = deterministic.task
        else:
            try:
                parsed = await ai.edit(current, instruction)
            except AIError as error:
                reason = escape(str(error))
                if update_id is None:
                    return lambda reason=reason: (
                        f"{reason}\nTask {position} is unchanged. Please try again later."
                    )
                def save_failed_edit() -> dict:
                    db.save_pending_task_edit(
                        update_id,
                        current["id"],
                        position,
                        instruction,
                        datetime.now(settings.tz),
                    )
                    text = (
                        f"<b>第 {position} 項任務剛剛沒能更新</b>\n"
                        f"{reason}\nTask {position} is unchanged. "
                        "The command is saved; use the button below to retry."
                    )
                    return message_bundle({
                        "text": text,
                        "parse_mode": "HTML",
                        "reply_markup": pending_edit_keyboard(update_id, position),
                    })
                return save_failed_edit
            except ValueError as error:
                return lambda reply=str(error): reply
        task_id = current["id"]
        def edit() -> dict:
            before = tasks.list_open(for_display=True)
            aliases = tasks.project_aliases()
            if edit_conflict(before, current):
                return message_bundle({"text": "This task changed while the edit was being prepared. "
                                       "Nothing was applied. Use /tasks, then send the changes again."})
            task = tasks.edit_with_undo(task_id, parsed.title, parsed.due_at, parsed.project, parsed.timing, tag_alias)
            if task is None:
                return message_bundle({
                    "text": f"Task {position} is no longer open. Nothing was applied.",
                    "parse_mode": None,
                })
            return message_bundle(
                {
                    "text": format_update_summary(
                        position, current, task, tag_alias=tag_alias, aliases=aliases
                    ),
                    "parse_mode": "HTML",
                    "task_id": task_id,
                    "reply_markup": edited_task_keyboard(task),
                },
                {
                    "text": format_updated_tasks(before, task, aliases=aliases, tag_alias=tag_alias),
                    "parse_mode": "HTML",
                },
            )
        return edit
    if re.match(r"^edit(?:\s|$)", command or "", re.IGNORECASE):
        return lambda: (
            "Specify the task and the change: /edit 1 移除期限 or /edit #42 your changes. "
            "Use /tasks to choose a task, or reply to its task card with your changes. No task was changed."
        )
    literal = re.fullmatch(r"add(?:\s+(.*))?", command or "", re.IGNORECASE | re.DOTALL)
    if literal:
        try:
            parsed = parse_literal_task(literal.group(1) or "")
        except ValueError as error:
            return lambda reply=str(error): reply
    else:
        return lambda: "我沒看懂這個指令，可以用 /info 看有哪些指令"
    return prepare_created_task(parsed, chat_id=chat_id)


def prepare_created_task(parsed, *, chat_id=None):
    return prepare_created_tasks([parsed], chat_id=chat_id)


def prepare_created_tasks(parsed_tasks, *, chat_id=None, planning_window=None, planning_minutes=None):
    aliases = tasks.project_aliases()
    def create() -> dict:
        before = tasks.list_open(for_display=True)
        queue = (db.get_task_action_state('learning:proposal-queue') or {}) if planning_window else None
        created = tasks.create_many(parsed_tasks)
        messages = creation_messages(created, settings.tz, aliases, task_card, task_edit_keyboard)
        # Read once before writes, preserving the Firestore transaction contract.
        after = sorted([*before, *created], key=task_sort_key)
        suggestions = [suggestion for task in created if (suggestion := task_review.new_task_suggestion(
            db, task, [*before, *created], aliases, chat_id, datetime.now(settings.tz)))]
        # A batch acknowledgement already contains every newly created task.
        # Keep the existing single-task list and its receipt/retry contract.
        listing = ([{"text": format_tasks(after, settings.tz, project_aliases=aliases), "parse_mode": "HTML"}]
                   if len(created) == 1 else [])
        if planning_window:
            for task in created:
                db._save_task_action_state(f"learning:task:{task['id']}", {
                    'status': 'queued', 'token': uuid4().hex,
                    'requested_minutes': planning_minutes,
                    'requested_window': dict(zip(('start', 'end'), (v.isoformat() for v in planning_window)))})
            ids = [task['id'] for task in created]
            db._save_task_action_state('learning:proposal-queue', {**queue,
                'active_task_id': queue.get('active_task_id') or ids[0],
                'requested_task_ids': list(dict.fromkeys([*queue.get('requested_task_ids', []), *ids]))})
            messages.append({'text': '已加入待辦，接著會在指定日期內尋找可用時段；安排結果會另外通知。',
                'planning_requested': True, 'planning_task_ids': ids})
        return message_bundle(*messages, *listing, *suggestions)
    return create


def format_updated_tasks(
    before: list[dict],
    updated: dict,
    *,
    aliases: dict[str, str] | None = None,
    tag_alias: tuple[str, str] | None = None,
) -> str:
    """Render the known transaction outcome without a Firestore read-after-write."""
    after = [{**item, **updated} if item["id"] == updated["id"] else item for item in before]
    after.sort(key=task_sort_key)
    display_aliases = dict(aliases or {})
    if tag_alias:
        display_aliases[tag_alias[0]] = tag_alias[1]
    return format_tasks(after, settings.tz, project_aliases=display_aliases)
