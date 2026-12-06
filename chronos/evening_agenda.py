"""Cloud-driven tomorrow agenda with per-part durable delivery receipts."""
from datetime import datetime, timedelta, time, timezone
from html import escape
from hashlib import sha256
import re
from uuid import uuid4

from .tasks import project_display_name


def render_agenda(events, day, tz, label="明天", db=None, now=None, show_task_ids=False, *, heading=None,
                  compact=False, show_project_tags=False, event_groups=None, completed_rows=frozenset()):
    if db is not None and heading is None:
        from .planning_holds import events as hold_events
        begin=datetime.combine(day,time.min,tz)
        events=[*events,*hold_events(db,max(begin,(now or datetime.now(tz))),begin+timedelta(days=1))]
    if heading is None:
        date = agenda_date(day)
        heading = f"<b>{date if compact else label + ' · ' + date}</b>"
    now = now or datetime.now(tz)
    project_aliases = None
    rows = []
    for event in events:
        title = escape((event.get("summary") or "未命名行程")[:500])
        if compact:
            title = " ".join(title.split())
        props = event.get("extendedProperties", {}).get("private", {})
        token = props.get("chronosToken")
        marker = "✓ 已完成" if id(event) in completed_rows else None
        if db is not None and token:
            current = None
            state = db.get_task_action_state("learning:history:" + token) or {}
            if not state and props.get("chronosTask"):
                current = db.get_task_action_state("learning:task:" + props["chronosTask"]) or {}
                if current.get("token") == token:
                    state = current
            outcome = state.get("feedback", {}).get("outcome")
            marker = {"done": "✓ 已完成", "partial": "◐ 做了一部分", "skipped": "− 已略過"}.get(outcome)
            task_id = str(props.get("chronosTask", ""))
            if marker is None and task_id.isdecimal():
                current = current if current is not None else db.get_task_action_state("learning:task:" + task_id) or {}
                if current.get("token") == token:
                    task = db.get_task(int(task_id))
                    if task and task.get("status") == "done":
                        marker = "✓ 已完成"
            finish = event.get("end", {}).get("dateTime")
            if marker is None and finish and datetime.fromisoformat(finish) <= now:
                marker = "◇ 還沒回報"
        if marker:
            title += (" · " if compact else "\n") + marker
        if event["start"].get("date"):
            start = event["start"]["date"]
            rows.append((start, f"全天 · {title}", event))
        else:
            start = datetime.fromisoformat(event["start"]["dateTime"]).astimezone(tz)
            end = datetime.fromisoformat(event["end"]["dateTime"]).astimezone(tz)
            duration = round((end.astimezone(timezone.utc) - start.astimezone(timezone.utc)).total_seconds() / 60)
            task_id = str(props.get("chronosTask", ""))
            task_suffix = f"({task_id})" if show_task_ids and re.fullmatch(r"[1-9][0-9]*", task_id) else ""
            begin = start.strftime("%H:%M") if start.date() == day else start.strftime("%m/%d %H:%M")
            stop = end.strftime("%H:%M") if end.date() == day else end.strftime("%m/%d %H:%M")
            if show_project_tags:
                hashtag = ""
                if db is not None and re.fullmatch(r"[1-9][0-9]*", task_id):
                    task = db.get_task(int(task_id))
                    if task and task.get("project"):
                        if project_aliases is None:
                            project_aliases = db.list_tag_aliases()
                        project = project_display_name(str(task["project"]), project_aliases)
                        hashtag = f" · #{escape(project)}"
                row = f"{begin}–{stop}{hashtag}\n{title}"
            else:
                row = f"{begin}–{stop} · {title}" if compact else f"{begin}–{stop} · {duration} 分鐘{task_suffix}\n{title}"
            rows.append((start.isoformat(), row, event))
    parts, text = [], heading
    first_row = True
    group = []
    for _, row, event in sorted(rows, key=lambda item: (item[0], item[1])):
        if len((text+row).encode('utf-16-le')) // 2 > 3000:
            parts.append(text)
            if event_groups is not None:
                event_groups.append(group)
            group = []
            text = heading + " · 續"
            first_row = True
        separator = "\n\n" if first_row or not compact else "\n"
        text += (separator if text else "") + row
        first_row = False
        group.append(event)
    parts.append(text if rows else (heading + "\n\n" if heading else "") + "沒有行程安排")
    if event_groups is not None:
        event_groups.append(group)
    return parts


def agenda_date(day):
    weekday = "一二三四五六日"[day.weekday()]
    return f"{day:%m/%d} ({weekday})"


def is_full_day(start, end):
    return start.time() == time.min and end == start + timedelta(days=1)


def render_window_agenda(events, start, end, tz, db=None):
    if is_full_day(start, end):
        heading = f"<b>{agenda_date(start.date())}</b>"
    else:
        heading = f"<b>{start:%m/%d %H:%M}–{end:%m/%d %H:%M}</b>"
    if db is not None:
        from .planning_holds import events as hold_events
        events=[*events,*hold_events(db,start,end)]
    return render_agenda(events, start.date(), tz, db=db, heading=heading, show_project_tags=True)


def window_agenda_messages(events, start, end, tz, db=None):
    options = {"delete_after_seconds": 15} if is_full_day(start, end) else {}
    return [
        {"text": part, "parse_mode": "HTML", **options}
        for part in render_window_agenda(events, start, end, tz, db=db)
    ]


async def tomorrow_agenda(calendar, settings, now=None, *, day_offset=1, db=None):
    return [message['text'] for message in await agenda_messages(calendar, settings, now, day_offset=day_offset, db=db)]


async def agenda_messages(calendar, settings, now=None, *, day_offset=1, db=None):
    """Read the remaining today or full future day without delivery receipts."""
    now = (now or datetime.now(settings.tz)).astimezone(settings.tz)
    day = now.date() + timedelta(days=day_offset)
    start = datetime.combine(day, time.min, settings.tz)
    end = start + timedelta(days=1)
    if day_offset == 0:
        start = now
    await calendar.verify_owner()
    events = await calendar.agenda(start, end)
    groups = []
    parts = render_agenda(events, day, settings.tz, "今天" if day_offset == 0 else "明天", db=db, now=now,
                          show_project_tags=day_offset == 0, event_groups=groups)
    messages = [{'text': part, 'parse_mode': 'HTML'} for part in parts]
    if day_offset == 0 and db is not None:
        from .agenda_context import snapshot
        for message, group in zip(messages, groups):
            message['today_agenda'] = snapshot(group, db, now, settings)
    return messages


async def send_evening_agenda(db, calendar, telegram, settings, now=None):
    if not settings.enable_learning_calendar:
        return {"enabled": False}
    now = (now or datetime.now(settings.tz)).astimezone(settings.tz)
    if now.hour != 21:
        return {"waiting_for": "21:00 Asia/Taipei"}
    day = now.date() + timedelta(days=1)
    key = "evening:agenda:" + day.isoformat()
    state = db.get_task_action_state(key)
    if not state:
        await calendar.verify_owner()
        start = datetime.combine(day, time.min, settings.tz)
        events = await calendar.agenda(start, start + timedelta(days=1))
        parts = render_agenda(events, day, settings.tz, db=db, now=now)
        state = db.mutate_task_action_state(key, lambda old: old or {"parts": parts, "next": 0, "status": "pending"})
    while state["next"] < len(state["parts"]):
        claim = uuid4().hex
        state = db.mutate_task_action_state(key, lambda old: {**old, "status": "sending", "claim": claim}
            if old["status"] == "pending" else old)
        if state.get("claim") != claim:
            if state["status"] in {"sending", "uncertain"}:
                raise RuntimeError("Evening agenda delivery needs inspection; no duplicate was sent.")
            return {"already_sent": True}
        try:
            result = await telegram.send_message(settings.telegram_chat_id, state["parts"][state["next"]], parse_mode="HTML", requires_response=False)
        except Exception:
            db.mutate_task_action_state(key, lambda old: {**old, "status": "uncertain"})
            raise RuntimeError("Evening agenda delivery is uncertain; inspect before retrying.") from None
        if not result.get("ok"):
            db.mutate_task_action_state(key, lambda old: {**old, "status": "pending"})
            raise RuntimeError("Evening agenda was rejected and remains pending.")
        state = db.mutate_task_action_state(key, lambda old: {**old, "next": old["next"] + 1,
            "status": "sent" if old["next"] + 1 == len(old["parts"]) else "pending"})
    return {"sent": len(state["parts"]), "for_date": day.isoformat()}


async def expire_legacy_agenda(db, telegram, settings, now):
    if not settings.telegram_chat_id:
        return
    key = "morning:agenda:" + (now.date() - timedelta(days=1)).isoformat()
    state = db.get_task_action_state(key) or {}
    if not state or state.get("expiry_managed"):
        return
    ids = dict.fromkeys(i for field in ("message_ids", "protected_message_ids", "old_message_ids")
                        for i in state.get(field, []))
    for message_id in ids:
        await telegram.track_delivery({"ok": True, "result": {"message_id": message_id}},
                                      settings.telegram_chat_id, requires_reply=False,
                                      deadline=now.timestamp())
    db.mutate_task_action_state(key, lambda old: {**old, "expiry_managed": True} if old == state else old)


async def send_today_agenda(db, calendar, telegram, settings, now=None):
    """Publish one current agenda, with all pages due to expire at local midnight."""
    if not settings.enable_learning_calendar:
        return {"enabled": False}
    now = (now or datetime.now(settings.tz)).astimezone(settings.tz)
    if now.hour < 8:
        return {"waiting_for": "08:00 Asia/Taipei"}

    day = now.date()
    key = "morning:agenda:" + day.isoformat()
    await calendar.verify_owner()
    start = datetime.combine(day, time.min, settings.tz)
    events = await calendar.agenda(start, start + timedelta(days=1))
    from .agenda_context import bind, snapshot
    groups = []
    context = snapshot(events, db, now, settings)
    entries = {id(event): entry for event, entry in zip(events, context["entries"])}
    completed = {key for key, entry in entries.items() if entry.get("completed_task_id")}
    parts = render_agenda(events, day, settings.tz, "今天", now=now, event_groups=groups,
                          completed_rows=completed)
    contexts = [{"date": context["date"], "entries": [entries[id(event)] for event in group]} for group in groups]
    import json
    fingerprint = sha256(json.dumps([parts, contexts], sort_keys=True).encode()).hexdigest()
    state = db.get_task_action_state(key)

    if state and state.get("status") in {"sending", "deleting", "uncertain"}:
        raise RuntimeError("Today's agenda delivery needs inspection; no duplicate was sent.")
    if state and state.get("status") == "sent" and state.get("fingerprint") == fingerprint and state.get("expiry_managed"):
        return {"changed": False, "for_date": day.isoformat()}

    claim = uuid4().hex
    if state and state.get("status") == "sent":
        old_message_ids = list(dict.fromkeys([*state.get("protected_message_ids", []), *state.get("message_ids", [])]))
        claimed = db.mutate_task_action_state(key, lambda old: {
            "status": "deleting", "claim": claim, "fingerprint": fingerprint,
            "parts": parts, "old_message_ids": old_message_ids, "next_delete": 0,
            "message_ids": [], "next_send": 0,
        } if old == state else old)
        if claimed.get("claim") != claim:
            return {"busy": True, "for_date": day.isoformat()}
    else:
        claimed = db.mutate_task_action_state(key, lambda old: old or {
            "status": "sending", "claim": claim, "fingerprint": fingerprint,
            "parts": parts, "message_ids": [], "next_send": 0,
        })
        if claimed.get("claim") != claim:
            if claimed.get("fingerprint") == fingerprint and claimed.get("status") == "sent":
                return {"changed": False, "for_date": day.isoformat()}
            return {"busy": True, "for_date": day.isoformat()}

    try:
        while claimed["status"] == "deleting" and claimed["next_delete"] < len(claimed["old_message_ids"]):
            message_id = claimed["old_message_ids"][claimed["next_delete"]]
            result = await telegram.request("deleteMessage", {
                "chat_id": settings.telegram_chat_id, "message_id": message_id,
            })
            description = result.get("description", "").casefold()
            if not result.get("ok") and "message to delete not found" not in description:
                raise RuntimeError("Telegram could not delete the previous agenda message.")
            claimed = db.mutate_task_action_state(key, lambda old: {
                **old, "next_delete": old["next_delete"] + 1,
            } if old and old.get("claim") == claim else old)
            if not claimed or claimed.get("claim") != claim:
                raise RuntimeError("Today's agenda delivery claim changed; inspect before retrying.")
        if claimed["status"] == "deleting":
            claimed = db.mutate_task_action_state(key, lambda old: {
                **old, "status": "sending",
            } if old and old.get("claim") == claim else old)

        while claimed["next_send"] < len(claimed["parts"]):
            result = await telegram.send_message(settings.telegram_chat_id,
                claimed["parts"][claimed["next_send"]], parse_mode="HTML", requires_response=True)
            if not result.get("ok"):
                raise RuntimeError("Today's agenda send was rejected and needs inspection.")
            message = result.get("result") or {}
            message_id = message.get("message_id")
            if not isinstance(message_id, int):
                raise RuntimeError("Today's agenda send needs inspection; Telegram returned no message ID.")
            bind(db, settings.telegram_chat_id, message_id, {"today_agenda": contexts[claimed["next_send"]]})
            await telegram.track_delivery(result, settings.telegram_chat_id, requires_reply=False,
                                          deadline=(start + timedelta(days=1)).timestamp())
            claimed = db.mutate_task_action_state(key, lambda old: {
                **old, "message_ids": [*old["message_ids"], message_id],
                "next_send": old["next_send"] + 1,
            } if old and old.get("claim") == claim else old)
            if not claimed or claimed.get("claim") != claim:
                raise RuntimeError("Today's agenda delivery claim changed; inspect before retrying.")
    except Exception:
        # A timeout may mean Telegram accepted a send or delete. Keep the claim
        # durable so the next poll cannot create duplicates or lose the receipt.
        db.mutate_task_action_state(key, lambda old: {
            **old, "status": "uncertain",
        } if old and old.get("claim") == claim and old.get("status") != "uncertain" else old)
        raise

    db.mutate_task_action_state(key, lambda old: {
        **old, "status": "sent", "claim": None, "expiry_managed": True,
        "old_message_ids": [], "next_delete": 0, "next_send": 0,
        "entries": [entry for context in contexts for entry in context["entries"]],
    } if old and old.get("claim") == claim else old)
    return {"sent": len(parts), "changed": bool(state), "for_date": day.isoformat()}
