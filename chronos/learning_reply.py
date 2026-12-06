"""Keep a pending study question from swallowing an unrelated owner request."""
import re
from datetime import datetime, timedelta
from html import escape
from uuid import uuid4
from .task_actions import task_fields
from .study_feedback import PROMPT


def cancel_request(text):
    return bool(re.fullmatch(r'\s*(?:/cancel(?:@[A-Za-z0-9_]+)?|取消(?:這次|这次)?(?:回報|回报|進度回報|进度回报)?|先不記錄(?:這次|这次)?(?:進度|进度)?)[。.!！]?\s*',text or '',re.I))


def new_request(text):
    from .calendar_replan import clears_all_day_tomorrow
    from .task_focus import window
    if clears_all_day_tomorrow(text) or window(text, datetime.now().astimezone()):
        return True
    return bool(re.search(r'安排|重排|改排|排到|移到|留給|留给|空出|騰出|腾出|查詢|查询|列出|新增|新建|(?:移除|刪除|删除|取消).{0,20}(?:行程|計畫|计划|安排)|\b(?:schedule|reschedule|replan|move|reserve|list|add|create)\b', text, re.I))


def stale(planner, task, state):
    token=uuid4().hex
    ref={'task_id':task['id'],'session_token':state['token'],'snapshot':task_fields(task),
         'expires_at':(datetime.now(planner.settings.tz)+timedelta(minutes=10)).isoformat()}
    planner.db.mutate_task_action_state('learning:feedback-refresh:'+token,lambda _:ref)
    current = ref['snapshot']
    previous = state.get('snapshot') or {}
    labels = {'title': '名稱', 'due_at': '期限', 'project': '標籤', 'timing': '時間或內容'}
    changes = '、'.join(label for field, label in labels.items() if current.get(field) != previous.get(field))
    title = escape(task['title'])
    return {'messages':[{'text':f'「{title}」的{changes or "任務資料"}有更新，剛才的進度沒有記錄。'
        '要補登的話，按「重新回報進度」，再輸入一次',
        'parse_mode':'HTML','learning_context_closed':True,'reply_markup':{'inline_keyboard':[[
            {'text':'重新回報進度','callback_data':f'learn:refreshfeedback:{task["id"]}:{token}'}]]}}]}


def refresh(planner, task_id, token):
    now=datetime.now(planner.settings.tz)
    def apply():
        ref=planner.db.get_task_action_state('learning:feedback-refresh:'+token) or {}
        task=planner.db.get_task(task_id)
        state=planner.get(task_id) or {}
        if (ref.get('task_id')!=task_id or ref.get('expires_at','')<=now.isoformat() or not task or task.get('status')!='open'
                or task_fields(task)!=ref.get('snapshot') or state.get('token')!=ref.get('session_token') or state.get('status')!='awaiting_feedback'):
            return '這個回報按鈕已經不能用了，剛才的進度沒有記錄。你可以用 /plan 查看最新安排'
        updated={k:v for k,v in state.items() if k!='partial_draft'}
        updated.update(snapshot=task_fields(task),previous_feedback_snapshot=state.get('previous_feedback_snapshot',state.get('snapshot')))
        planner.db._save_task_action_state(f'learning:task:{task_id}',updated)
        planner.db._save_task_action_state('learning:feedback-refresh:'+token,{})
        return {'messages':[{'text':PROMPT,'reply_markup':{'force_reply':True},
            'learning_edit':{'task_id':task_id,'token':state['token'],'mode':'feedback'}}]}
    return planner.db._run_task_action(apply)
