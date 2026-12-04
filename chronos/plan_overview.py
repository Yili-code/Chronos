"""Read-only, bounded Telegram views for execution planning."""
from html import escape
from datetime import datetime

PAGE_SIZE = 6
PENDING = {"queued", "needs_replan", "cancelled", "no_slot"}
LABELS = {
    "planning": "正在找時段", "queued": "待安排",
    "proposed": "等你確認", "creating": "正在加入行事曆",
    "editing": "等你選擇", "scheduled": "已安排",
    "awaiting_feedback": "等你回報", "awaiting_resolution": "等你確認下一步", "no_slot": "還沒找到時段",
    "needs_replan": "待安排", "postponed": "暫緩",
    "backward_managed": "依期限規劃", "rejected": "略過",
    "cancelled": "已取消安排", "finished": "已完成",
}


def view(planner, section="summary", page=0):
    items = [(task, planner.get(task["id"])) for task in planner.db.list_open_tasks()]
    items = [(task, state) for task, state in items if state]
    rows = []
    lines = []
    if not planner.calendar.configured():
        lines.append("還需要授權 Google Calendar")
    if section == "summary":
        pending = [(task, state) for task, state in items if state["status"] in PENDING]
        deferred = sum(state["status"] == "postponed" for _, state in items)
        scheduled = sum(state["status"] == "scheduled" for _, state in items)
        attention = sum(state["status"] in {"proposed", "editing", "awaiting_feedback", "awaiting_resolution"}
                        or state.get("delivery", "").endswith(("_uncertain", "_sending"))
                        for _, state in items)
        if not items:
            lines.append("目前還沒有任務安排，可以用 /task 選一項來排時間")
        else:
            lines.append(f"{len(pending)} 項待安排、{deferred} 項暫緩、{scheduled} 項已安排")
            if attention:
                lines.append(f"有 {attention} 項等你回覆或確認，可以打開詳細內容看看")
            if pending:
                lines.extend(["", "你想先安排哪一項？"])
                for task, _ in pending[:2]:
                    rows.append([{"text": short(task["title"]),
                                  "callback_data": f"task:plan:{task['id']}"}])
            rows.append([{"text": "查看所有安排", "callback_data": "planview:all:0"}])
            if scheduled:
                rows.append([{"text": "已安排的任務", "callback_data": "planview:scheduled:0"}])
    else:
        selected = [(task, state) for task, state in items
                    if section != "scheduled" or state["status"] == "scheduled"]
        page = min(max(page, 0), max(0, (len(selected) - 1) // PAGE_SIZE))
        lines.append("<b>已安排的任務</b>" if section == "scheduled" else "<b>所有任務安排</b>")
        for task, state in selected[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
            label = LABELS.get(state["status"], "待確認")
            if planner.settings.learning_auto_accept and state['status'] == 'proposed' and not state.get('calendar_moves'):
                label = '正在安排時段'
            if state.get("delivery", "").endswith(("_uncertain", "_sending")):
                label += " · 需要確認訊息是否送達"
            lines.extend(["", f"<b>{escape(short(task['title'], 140))}</b>", escape(label)])
            if state.get("start") and state.get("end"):
                start = datetime.fromisoformat(state["start"]).astimezone(planner.settings.tz)
                end = datetime.fromisoformat(state["end"]).astimezone(planner.settings.tz)
                lines.append(f"{start:%m/%d %H:%M}–{end:%m/%d %H:%M}")
            if state['status'] == 'scheduled' and state.get('token'):
                rows.append([{'text': '調整時間', 'callback_data': f"learn:adjustbooked:{task['id']}:{state['token']}"}])
            if state['status'] == 'awaiting_resolution':
                rows.append([{'text': '確認下一步', 'callback_data': f"learn:recover:{task['id']}:{state['token']}"}])
            if state["status"] in PENDING | {"postponed"}:
                rows.append([{"text": "安排 " + short(task["title"], 45),
                              "callback_data": f"task:plan:{task['id']}"}])
        if not selected:
            lines.append("這裡目前沒有任務安排")
        navigation = []
        if page:
            navigation.append({"text": "上一頁", "callback_data": f"planview:{section}:{page - 1}"})
        if (page + 1) * PAGE_SIZE < len(selected):
            navigation.append({"text": "下一頁", "callback_data": f"planview:{section}:{page + 1}"})
        if navigation:
            rows.append(navigation)
        rows.append([{"text": "回總覽", "callback_data": "planview:summary:0"}])
    return {"text": "\n".join(lines), "parse_mode": "HTML",
            "reply_markup": {"inline_keyboard": rows}}


def short(text, limit=60):
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"
