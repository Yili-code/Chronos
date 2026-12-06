"""Telegram availability preview for an existing booking."""
from datetime import datetime, time, timedelta

from .google_calendar import CalendarError
from .learning_calendar import find_slot
from .study_reflow import bounds
from .study_reschedule import scheduling_inputs


async def adjustment_card(planner, task, state, now, *, requested_day=None, priority=None):
    cfg = planner.settings
    stop = now + timedelta(days=7)
    binding = dict(task_id=task['id'], token=state['token'], mode='booked',
                   original=state['start'], original_end=state['end'], choices=[])
    start, end = (datetime.fromisoformat(state[k]).astimezone(cfg.tz) for k in ('start', 'end'))
    lines = [task['title'][:120], f"原安排 {start:%m/%d %H:%M}–{end:%H:%M}（{state['minutes']} 分鐘）"]
    buttons = []
    try:
        await planner.calendar.verify_owner()
        events = await planner.calendar.agenda(now, stop)
        busy, reserved, budget, policy = scheduling_inputs(planner, task['id'], state, events, now, 8)
        related_day = requested_day or start.date()
        upcoming = sorted(((bounds(e, cfg.tz), e) for e in events), key=lambda item: (
            item[0][0].date() != related_day, item[0]))
        lines.extend(["", "近期行程（最多顯示 8 筆）"])
        for (begin, finish), event in upcoming[:8]:
            lines.append(f"{begin:%m/%d %H:%M}–{finish:%m/%d %H:%M} {event.get('summary', '忙碌')[:60]}")
        if not upcoming:
            lines.append("未來七天沒有其他行程。")
        lines.extend(["", "相關日期的行事曆空檔（工作時段內）"])
        occupied = sorted(bounds(e, cfg.tz) for e in events if e.get("transparency") != "transparent")
        days = {now.date() + timedelta(days=offset) for offset in range(3)}
        days.update(day for day in (start.date(), related_day) if now.date() <= day <= stop.date())
        for day in sorted(days):
            midnight = datetime.combine(day, time(), cfg.tz)
            cursor = max(now, midnight + timedelta(hours=cfg.learning_start_hour))
            limit = midnight + timedelta(hours=cfg.learning_end_hour)
            gaps = []
            for left, right in occupied + [(limit, limit)]:
                if cursor >= limit:
                    break
                if left > cursor:
                    gaps.append(f"{cursor:%H:%M}–{min(left, limit):%H:%M}")
                cursor = max(cursor, right)
            lines.append(f"{day:%m/%d} " + ("、".join(gaps[:6]) or "無空檔") + (" 等" if len(gaps) > 6 else ""))
        lines.extend(["", "最早可用空檔"])
        cursor = now
        if requested_day and now.date() < requested_day <= stop.date():
            cursor = datetime.combine(requested_day, time(), cfg.tz)
        choices_start = cursor
        while len(buttons) < 3:
            slot = find_slot(task, now, busy, reserved, cfg, state['minutes'], budget, policy,
                             window=(cursor, stop))
            if not slot and not buttons and choices_start != now:
                choices_start = cursor = now
                continue
            if not slot:
                break
            begin, finish = slot
            cursor = finish
            if slot == (start, end):
                cursor = begin + timedelta(minutes=15)
                continue
            label = f"{begin:%m/%d %H:%M}–{finish:%H:%M}"
            index = len(buttons)
            lines.append(label)
            binding['choices'].append(begin.strftime('%Y-%m-%d %H:%M'))
            buttons.append([dict(text=label, callback_data=f"learn:pick{index}:{task['id']}:{state['token']}")])
        if not buttons:
            lines.append("未來七天沒有符合任務時長與排程設定的空檔。")
    except CalendarError:
        lines.append("目前無法讀取完整行程，請稍後重試。")
    if priority:
        binding['priority_start'], binding['priority_end'] = [value.isoformat() for value in priority]
        from .priority_reflow import outside_hours
        relax = outside_hours(cfg, *priority)
        action = 'reflowhours' if relax else 'reflow'
        label = '本次放寬工作時段' if relax else '重排衝突行程'
        buttons.append([
            dict(text=label, callback_data=f"learn:{action}:{task['id']}:{state['token']}"),
            dict(text="保留原安排", callback_data=f"learn:keepbooked:{task['id']}:{state['token']}"),
        ])
    lines.append("")
    lines.append("可直接回覆新的日期、時間及時長，或輸入 /cancel 保留原安排。")
    return {'messages': [dict(text='\n'.join(lines), learning_edit=binding,
                              reply_markup={'inline_keyboard': buttons} if buttons else {'force_reply': True})]}


async def select_slot(planner, chat_id, message_id, task_id, token, index, update_id,
                      *, instruction=None, now=None):
    key = f'learning:edit-chat:{chat_id}'
    pending = planner.db.get_task_action_state(key) or {}
    state = planner.get(task_id) or {}
    now = now or datetime.now(planner.settings.tz)
    if (pending.get('prompt_message_id') != message_id or pending.get('task_id') != task_id
            or pending.get('token') != token or state.get('token') != token
            or state.get('status') != 'scheduled' or pending.get('original') != state.get('start')
            or pending.get('original_end') != state.get('end') or pending.get('expires_at', '') <= now.isoformat()
            or (isinstance(index, int) and index >= len(pending.get('choices', [])))
            or (isinstance(index, str) and not pending.get('priority_start'))):
        return '這份空檔清單已過期，請重新開啟改期。'
    if index == 'keepbooked':
        result = '已保留原安排。'
    elif index in {'reflow', 'reflowhours'}:
        from .task_slot import preview
        task = planner.db.get_task(task_id)
        if not task or task.get('status') != 'open':
            return '這項任務已結束。'
        start = datetime.fromisoformat(pending['priority_start'])
        end = datetime.fromisoformat(pending['priority_end'])
        result = await preview(planner, chat_id, task, instruction or '', update_id, now, start=start,
                               minutes=int((end - start).total_seconds() / 60), priority=True,
                               execute=instruction is not None, relax_target_hours=index == 'reflowhours')
        if isinstance(result, str) and result.startswith('無法'):
            return result
    else:
        result = await planner.revise(task_id, token, pending['choices'][index], now, update_id=update_id)
    planner.db.mutate_task_action_state(key, lambda current: {} if current == pending else current)
    return result
