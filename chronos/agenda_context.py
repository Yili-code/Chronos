"""Persist the agenda actually sent; titles are data, never routing authority."""
import re
from .task_actions import task_fields


def snapshot(events, db, now, settings):
    entries = []
    for event in events:
        props = event.get('extendedProperties', {}).get('private', {})
        task_id = str(props.get('chronosTask', ''))
        task = db.get_task(int(task_id)) if re.fullmatch(r'[1-9][0-9]{0,18}', task_id) else None
        state = db.get_task_action_state('learning:task:' + task_id) if task else None
        owned = (state and event.get('id') and props.get('chronosToken')
                 and state.get('event_id') == event.get('id')
                 and state.get('token') == props.get('chronosToken')
                 and event.get('_calendar_id', 'primary') in {'primary', settings.calendar_id, settings.calendar_account})
        status = state.get('status') if owned else None
        completed = status in {'scheduled', 'awaiting_feedback'} and task.get('status') == 'done'
        linked = status == 'scheduled' and task.get('status') == 'open'
        entries.append({'title': event.get('summary') or 'Untitled event',
                        'start': event.get('start', {}), 'end': event.get('end', {}),
                        'event_id': event.get('id'), 'task_id': task['id'] if linked else None,
                        **({'completed_task_id': task['id']} if completed else {}),
                        'snapshot': task_fields(task) if linked or completed else None,
                        'plan': {key: state.get(key) for key in ('status', 'token', 'event_id', 'start', 'end')} if linked or completed else None})
    return {'date': now.date().isoformat(), 'entries': entries}


def bind(db, chat_id, message_id, message):
    if message.get('today_agenda') is not None:
        context = message['today_agenda']
        db.mutate_task_action_state(f'agenda:message:{chat_id}:{message_id}', lambda old: context)
        db.mutate_task_action_state(f'agenda:recent:{chat_id}:{context["date"]}', lambda old: {
            'entries': list({entry.get('event_id') or (entry['title'], str(entry['start'])): entry
                for entry in [*(old or {}).get('entries', []), *context['entries']]}.values())})


def current(db, context):
    for entry in context['entries']:
        if entry.get('task_id') is None:
            continue
        task = db.get_task(entry['task_id'])
        if not task or task.get('status') != 'open' or task_fields(task) != entry['snapshot']:
            return False
        state = db.get_task_action_state('learning:task:' + str(entry['task_id'])) or {}
        if {key: state.get(key) for key in entry['plan']} != entry['plan']:
            return False
    return True


STALE = '這份行程的任務或安排已變更，請重新輸入 /today 確認。沒有變更。'


async def prepare(app, context, text, *, chat_id, update_id):
    from .intents import prepare as prepare_intent
    if text.startswith('/'):
        return await app.prepare_message(text, update_id=update_id, chat_id=chat_id)
    if context.get('date') != app.datetime.now(app.settings.tz).date().isoformat():
        return lambda: '這份 today 行程已過期，請重新輸入 /today。沒有變更。'
    if not current(app.db, context):
        return lambda: STALE
    changing = re.search(r'取消|刪|删|改|移|挪|提前|延後|完成|做完|\b(cancel|delete|move|change|complete|done)\b', text, re.I)
    names = named_entries(text, context["entries"], app.datetime.now(app.settings.tz))
    ordinals = set(re.findall(r'第([0-9一二三四五六七八九十]+)[個項筆]', text))
    multiple = (len(names) > 1 or len(ordinals) > 1 or re.search(
        r'全部|全都|都標|都完成|這[兩二三四五六七八九十0-9幾]+[個項筆]|\b(all|both)\b', text, re.I))
    if changing and multiple and len(context['entries']) > 1:
        return lambda: '請一次指定一項行程；清單可能包含未連結任務的 Calendar 活動，尚未變更任何項目。'
    match = re.search(r'第([0-9一二三四五六七八九十]+)[個項筆]', text)
    bound = None
    selected = None
    if match:
        value = match[1]
        position = int(value) if value.isdecimal() else {'一': 1, '二': 2, '三': 3, '四': 4, '五': 5,
                                                       '六': 6, '七': 7, '八': 8, '九': 9, '十': 10}.get(value, 0)
        if not 1 <= position <= len(context['entries']):
            return lambda: '這份行程沒有該順位，請重新指定行程名稱。沒有變更。'
        selected = context['entries'][position - 1]
    else:
        if len(names) == 1:
            selected = names[0]
    if selected is not None:
        bound = selected.get('task_id')
        if bound is None and changing:
            if reply := completed_reply(app.db, text, [selected], app.tasks.list_open(), app.datetime.now(app.settings.tz)):
                return lambda: reply
            return lambda: ('這一列是未連結任務的 Calendar 活動，目前不支援從 /today 直接修改、取消或標記完成。'
                            '請到 Calendar 操作；沒有變更。')
    elif changing and len(context['entries']) > 1:
        return lambda: '要調整哪一項行程？請提供名稱或這份清單中的順位，以及希望的新時間或時段。沒有變更。'
    return await prepare_intent(app, text, update_id=update_id, chat_id=chat_id,
                                bound_task_id=bound, agenda_context=context)


def normalized(text):
    return ''.join(char for char in text.casefold() if char.isalnum())


def named_entries(text, entries, now):
    from datetime import datetime
    from .study_feedback import number, NUMBER
    from .task_references import operation_text

    reference = normalized(operation_text(text))
    exact = [entry for entry in entries if len(normalized(entry['title'])) >= 2 and normalized(entry['title']) in reference]
    if exact:
        # A shorter title contained in a matched longer title is still ambiguous.
        return exact
    if re.search(r'下一[個个項项]|接下來那[個項]', text):
        upcoming = [(datetime.fromisoformat(entry['start']['dateTime']), entry)
                    for entry in entries if entry.get('start', {}).get('dateTime')]
        upcoming = [(start, entry) for start, entry in upcoming if start >= now]
        first = min((start for start, _ in upcoming), default=None)
        return [entry for start, entry in upcoming if start == first]
    clock = re.search(r'(上午|下午|晚上|中午)?\s*(' + NUMBER + r')\s*(?:點|点|:(\d{2}))\s*(?:那|的|這)', text)
    if clock:
        hour, minute = int(number(clock[2])), int(clock[3] or 0)
        if clock[1] in {'下午', '晚上', '中午'} and hour < 12:
            hour += 12
        offset = 2 if '後天' in text else 1 if '明天' in text else 0
        from datetime import timedelta
        target = now.date() + timedelta(days=offset)
        result = []
        for entry in entries:
            if value := entry.get('start', {}).get('dateTime'):
                start = datetime.fromisoformat(value).astimezone(now.tzinfo)
                if (start.date(), start.hour, start.minute) == (target, hour, minute):
                    result.append(entry)
        return result
    fragment = re.fullmatch(r'(?:我)?(?:剛剛|剛才|已經|已|提前|把|將|幫我|請)*(.*?)(?:已經|已|提前)*(?:完成了?|做完了?|取消(?:排程|安排)?)[。！!]*', text.strip())
    if not fragment:
        fragment = re.fullmatch(r'(?:請|幫我|把|將)*\s*取消\s*(.+?)(?:的?(?:排程|安排|預約))?[。！!]*', text.strip())
    if not fragment:
        return []
    needle = normalized(fragment[1]).removesuffix('這項任務').removesuffix('這個任務')
    return [entry for entry in entries if len(needle) >= 3 and needle in normalized(entry['title'])]


def recent_entries(db, chat_id, now):
    day = now.date().isoformat()
    pushed = db.get_task_action_state(f'morning:agenda:{day}') or {}
    queried = db.get_task_action_state(f'agenda:recent:{chat_id}:{day}') or {}
    entries = {entry.get('event_id') or (entry['title'], str(entry['start'])): entry
               for entry in [*pushed.get('entries', []), *queried.get('entries', [])]}
    return list(entries.values())


def cancel_request(text):
    first = re.split(r'[，,。；;\n]', text.strip(), maxsplit=1)[0]
    return bool(re.match(r'^(?:請|幫我|把|將)*\s*取消(?:.{0,50})$', first)
                and not re.search(r'提醒|詢問|確認|會議|課程|[？?]', text))


def operation(text, tasks, entries, now, bound, recent, pending):
    """Fast path for explicit reports and cancellation. The classifier handles other phrasing."""
    from .intents import Intent
    from .task_completion import reported_minutes
    from .task_references import nonoperative

    first = re.split(r'[，,。；;\n]', text.strip(), maxsplit=1)[0]
    if not first or nonoperative(text) or re.search(r'[？?]|請問|如何|怎麼|翻譯|假設|如果|不要.{0,6}取消', first):
        return None
    complete = completion_report(first, text)
    cancelled = cancel_request(first)
    if (not complete and not cancelled) or re.search(r'全部|全都|都完成|順便|以及|和.{1,20}一起|\b(?:all|both)\b', first, re.I):
        return None
    # Search IDs from the live Tasks List alongside the exact event rows.
    live = {task['id']: task for task in tasks}
    hits = named_entries(first, [*entries, *({'title': t['title'], 'task_id': t['id']} for t in tasks)], now)
    ids = list(dict.fromkeys(e['task_id'] for e in hits if e.get('task_id') in live))
    if any(e.get('task_id') not in live for e in hits):
        return None
    if not ids and not hits and re.search(r'剛(?:剛|才)那[個項]|這[個項]|那[個項]|^取消(?:排程|安排)?$', first):
        previous = (recent or {}).get('task_ids', [])
        ids = [bound] if bound in live else [i for i in previous if i in live] if not pending else []
    if not ids and bound in live and re.fullmatch(r'(?:我)?(?:已經|已|提前)?(?:完成了?|做完了?|取消(?:排程|安排)?)', first):
        ids = [bound]
    if not ids:
        return None
    return Intent(action='task_complete' if complete else 'plan_edit', task_ids=ids,
                  target_selection='single' if len(ids) == 1 else 'ambiguous',
                  instruction=text, minutes=reported_minutes(text) if complete else None)


def completion_report(first, text):
    from .task_references import completion_blocked

    return bool((re.search(r'(?:完成了?|做完了?|finished|completed)$', first, re.I)
                 or re.match(r'^(?:我)?(?:剛剛|剛才|已經|已|提前)+(?:完成|做完)', first))
                and not completion_blocked(text)
                and not re.search(r'部分|一半|還剩|順便|然後|並且|[？?]', first))


def completed_reply(db, text, entries, open_tasks, now):
    from html import escape

    first = re.split(r'[，,。；;\n]', text.strip(), maxsplit=1)[0]
    if not completion_report(first, text):
        return None
    hits = named_entries(first, [*entries, *({'title': task['title'], 'task_id': task['id']}
                                          for task in open_tasks)], now)
    if len(hits) != 1 or not (task_id := hits[0].get('completed_task_id')):
        return None
    task = db.get_task(task_id)
    if task and task.get('status') == 'done':
        return f'「{escape(task["title"])}」先前已標記完成。行程表上顯示的是原訂 Calendar 時段。'
    return None
