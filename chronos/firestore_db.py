from __future__ import annotations


import json
import re
from contextvars import ContextVar
from datetime import datetime
from dataclasses import replace
from typing import Callable
from zoneinfo import ZoneInfo

from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

from .course_tags import assignment_project
from .reply_policy import is_no_change_reply
from .course_tracking import ProgressReportKind, ProgressSession, accept_reply, mark_missed_at_day_end
from .course_tracking_store import course_progress_receipt, session_from_firestore, session_to_firestore
from .assignments import Assignment, to_record, from_record, set_deadline, owner_deadline_edit
from .task_timing import normalize_timing, task_sort_key
from .task_actions import TaskActions, task_fields
from .database_metrics import measured
from .assignment_bridge import TRACKED_COURSES


class FirestoreDatabase(TaskActions):
    """Firestore-backed task and Telegram receipt repository for Cloud Run."""

    def __init__(self, project_id: str | None, database_id: str, collection_prefix: str, *, credentials=None, tz=None):
        if not re.fullmatch(r"[A-Za-z0-9_-]+", collection_prefix):
            raise ValueError("CHRONOS_FIRESTORE_COLLECTION_PREFIX may contain only letters, digits, underscores, and hyphens")
        self.tz = tz or ZoneInfo('Asia/Taipei')
        options = {"credentials": credentials} if credentials is not None else {}
        self.client = firestore.Client(project=project_id, database=database_id, **options)
        self.tasks = self.client.collection(f"{collection_prefix}_tasks")
        self.updates = self.client.collection(f"{collection_prefix}_telegram_updates")
        self.task_messages = self.client.collection(f"{collection_prefix}_telegram_task_messages")
        self.pending_task_edits = self.client.collection(f"{collection_prefix}_pending_task_edits")
        self.meta = self.client.collection(f"{collection_prefix}_meta")
        self.mail_state = self.client.collection(f"{collection_prefix}_mail_state")
        self.task_action_state = self.client.collection(f"{collection_prefix}_task_action_state")
        self.course_sessions = self.client.collection(f"{collection_prefix}_course_sessions")
        self.study_deliveries = self.client.collection(f"{collection_prefix}_study_deliveries")
        self.assignments = self.client.collection(f"{collection_prefix}_assignments")
        self.exams = self.client.collection(f"{collection_prefix}_exams")
        self.announcements = self.client.collection(f"{collection_prefix}_announcements")
        self.ai_usage = self.client.collection(f"{collection_prefix}_ai_usage")
        self.course_day_decisions = self.client.collection(f"{collection_prefix}_course_day_decisions")
        self.exam_notice_plans = self.client.collection(f"{collection_prefix}_exam_notice_plans")
        self._transaction: ContextVar[firestore.Transaction | None] = ContextVar(
            "firestore_transaction", default=None
        )

    def initialize(self) -> None:
        # Firestore collections are created on their first write.
        return None

    def _run_task_action(self, operation):
        return self._run_transaction(lambda transaction: operation())

    @measured
    def get_task_action_state(self, key):
        snapshot = self.task_action_state.document(key).get(transaction=self._transaction.get())
        return snapshot.to_dict() if snapshot.exists else None

    def _save_task_action_state(self, key, state):
        self._transaction.get().set(self.task_action_state.document(key), state)

    def _load_task_action(self, task_id):
        transaction = self._transaction.get()
        snapshot = self.tasks.document(str(task_id)).get(transaction=transaction)
        if not snapshot.exists or snapshot.get("status") != "open":
            return None
        linked = list(self.assignments.where(filter=FieldFilter("task_id", "==", task_id)).stream(transaction=transaction))
        return {"task": task_fields(snapshot.to_dict()), "aliases": self.list_tag_aliases(),
                "assignments": {item.id: item.to_dict() for item in linked}}

    def _write_task_action(self, task_id, state, aliases):
        transaction = self._transaction.get()
        transaction.update(self.tasks.document(str(task_id)), state["task"])
        for key, linked in state["assignments"].items():
            transaction.set(self.assignments.document(key), linked)
        if state["aliases"]:
            restored = dict(aliases)
            for key, alias in state["aliases"].items():
                if alias is None:
                    restored.pop(key, None)
                else:
                    restored[key] = alias
            transaction.set(self.meta.document("tag_aliases"), restored)

    @measured
    def check_ready(self) -> None:
        self.meta.document("runtime").get()

    def get_mail_state(self, key):
        snapshot = self.mail_state.document(key).get(transaction=self._transaction.get())
        return snapshot.to_dict() if snapshot.exists else None

    def mutate_mail_state(self, key, transition):
        def mutate(transaction):
            reference = self.mail_state.document(key)
            snapshot = reference.get(transaction=transaction)
            state = transition(snapshot.to_dict() if snapshot.exists else None)
            transaction.set(reference, state)
            return state
        return self._run_transaction(mutate)

    def compare_mail_states(self, expected, changes):
        """Read all guards before writing any local workflow state."""
        if not set(changes) <= set(expected):
            raise ValueError("Mail changes require an expected state")
        def apply(transaction):
            current = {}
            refs = {key: self.mail_state.document(key) for key in expected}
            for key, ref in refs.items():
                snapshot = ref.get(transaction=transaction)
                current[key] = snapshot.to_dict() if snapshot.exists else None
            if current != expected:
                return False
            for key, value in changes.items():
                transaction.set(refs[key], value)
            return True
        return self._run_transaction(apply)

    def mutate_study_delivery(self, key: str, transition: Callable) -> dict:
        """Transaction callbacks must be pure: Firestore can replay them."""
        def mutate(transaction):
            reference = self.study_deliveries.document(key)
            snapshot = reference.get(transaction=transaction)
            state = transition(snapshot.to_dict() if snapshot.exists else None)
            transaction.set(reference, state)
            return state

        return self._run_transaction(mutate)

    def get_study_delivery(self, key: str) -> dict | None:
        snapshot = self.study_deliveries.document(key).get()
        return snapshot.to_dict() if snapshot.exists else None

    def list_failed_study_deliveries(self) -> list[str]:
        query = self.study_deliveries.where(filter=FieldFilter("status", "in", ["uncertain", "failed"]))
        return [snapshot.id for snapshot in query.stream() if not snapshot.id.startswith("notice:")]

    @staticmethod
    def _task_data(task_id: int, data: dict) -> dict:
        return {"id": task_id, "timing": {}, **data}

    def _run_transaction(self, operation):
        active = self._transaction.get()
        if active is not None:
            return operation(active)
        transaction = self.client.transaction()

        @firestore.transactional
        def run(active_transaction):
            token = self._transaction.set(active_transaction)
            try:
                return operation(active_transaction)
            finally:
                self._transaction.reset(token)

        return run(transaction)

    def bind_task_message(self, chat_id: int, message_id: int, task_id: int) -> None:
        self.task_messages.document(f"{chat_id}_{message_id}").set({"task_id": task_id})

    def task_for_message(self, chat_id: int, message_id: int) -> int | None:
        snapshot = self.task_messages.document(f"{chat_id}_{message_id}").get()
        return snapshot.get("task_id") if snapshot.exists else None

    def create_task(self, title: str, due_at: datetime | None, project: str | None, created_at: datetime, timing: dict | None = None) -> dict:
        return self.create_tasks([{"title": title, "due_at": due_at, "project": project, "timing": timing}], created_at)[0]

    def create_tasks(self, items: list[dict], created_at: datetime) -> list[dict]:
        normalized = [{**item, "timing": normalize_timing(item.get("timing"), item.get("due_at"))} for item in items]
        def create(transaction):
            counter_ref = self.meta.document("task_counter")
            counter = counter_ref.get(transaction=transaction)
            next_id = int(counter.get("next_id")) if counter.exists else 1
            result = []
            for offset, item in enumerate(normalized):
                task_id = next_id + offset
                data = {"title": item["title"], "project": item.get("project"),
                        "due_at": item["due_at"].isoformat() if item.get("due_at") else None,
                        "timing": item["timing"], "status": "open",
                        "created_at": created_at.isoformat(), "completed_at": None}
                transaction.create(self.tasks.document(str(task_id)), data)
                result.append(self._task_data(task_id, data))
            transaction.set(counter_ref, {"next_id": next_id + len(normalized)})
            return result
        active = self._transaction.get()
        return create(active) if active is not None else self._run_transaction(create)

    def continue_task(self, task, title, now):
        """Read linked records before staging any transaction writes."""
        transaction = self._transaction.get()
        linked = list(self.assignments.where(filter=FieldFilter('task_id', '==', task['id'])).stream(transaction=transaction))
        successor = self.create_task(title, datetime.fromisoformat(task['due_at']) if task.get('due_at') else None,
                                     task.get('project'), now, task.get('timing'))
        transaction.update(self.tasks.document(str(task['id'])),
                           {'status': 'done', 'completed_at': now.isoformat()})
        for assignment in linked:
            data = assignment.to_dict()
            data['record']['completed_at'] = now.isoformat()
            transaction.set(assignment.reference, data)
        return successor

    def get_task(self, task_id: int) -> dict | None:
        """Read completion evidence with the active transaction when present."""
        snapshot = self.tasks.document(str(task_id)).get(transaction=self._transaction.get())
        return self._task_data(task_id, snapshot.to_dict()) if snapshot.exists else None

    @measured
    def list_open_tasks(self) -> list[dict]:
        query = self.tasks.where(filter=FieldFilter("status", "==", "open"))
        active = self._transaction.get()
        snapshots = query.stream(transaction=active) if active is not None else query.stream()
        result = [self._task_data(int(snapshot.id), snapshot.to_dict()) for snapshot in snapshots]
        assignments = self.assignments.stream(transaction=active) if active is not None else self.assignments.stream()
        excluded = {data['task_id'] for snapshot in assignments
                    if (data := snapshot.to_dict())['record'].get('course_id') not in TRACKED_COURSES}
        return sorted((task for task in result if task['id'] not in excluded), key=lambda task: task_sort_key(task, self.tz))

    def create_assignment(self, assignment: Assignment) -> dict:
        def create(transaction):
            ref = self.assignments.document(assignment.key)
            snapshot = ref.get(transaction=transaction)
            if snapshot.exists:
                data = snapshot.to_dict()
                return {"task_id": data["task_id"], "assignment": from_record(data["record"])}
            task = self.create_task(assignment.title, assignment.deadline, assignment_project(assignment.course_id), assignment.discovered_at)
            transaction.create(ref, {"task_id": task["id"], "record": to_record(assignment)})
            return {"task_id": task["id"], "assignment": assignment}
        return self._run_transaction(create)

    def get_assignment(self, key: str) -> dict | None:
        def read(transaction):
            snapshot = self.assignments.document(key).get(transaction=transaction)
            if not snapshot.exists:
                return None
            data = snapshot.to_dict()
            task = self.tasks.document(str(data["task_id"])).get(transaction=transaction)
            item = from_record(data["record"])
            if task.exists and task.get("completed_at"):
                item = replace(item, completed_at=datetime.fromisoformat(task.get("completed_at")))
            return {"task_id": data["task_id"], "assignment": item, "task_exists": task.exists}
        return self._run_transaction(read)

    @measured
    def list_assignment_keys(self) -> list[str]:
        return sorted(snapshot.id for snapshot in self.assignments.stream())

    def refresh_assignment(self, incoming):
        from .assignments import merge_source_observation
        def refresh(transaction):
            ref = self.assignments.document(incoming.key)
            snapshot = ref.get(transaction=transaction)
            if not snapshot.exists:
                return False
            data = snapshot.to_dict()
            task_ref = self.tasks.document(str(data['task_id']))
            task = task_ref.get(transaction=transaction)
            if not task.exists or task.get('status') != 'open':
                return False
            previous = from_record(data['record'])
            merged = merge_source_observation(previous, incoming)
            if merged == previous:
                return False
            title = merged.title if task.get('title') == previous.title else task.get('title')
            transaction.set(ref, {**data, 'record': to_record(merged)})
            transaction.update(task_ref, {'title': title, 'due_at': merged.deadline.isoformat() if merged.deadline else None})
            return True
        return self._run_transaction(refresh)

    def get_calendar_snapshot(self):
        snapshot = self.meta.document("academic_calendar").get()
        return snapshot.to_dict() if snapshot.exists else None

    def save_exam(self, record):
        from .exams import validate_exam, exam_key
        record = validate_exam(record)
        def save(transaction):
            transaction.set(self.exams.document(exam_key(record)), record)
            return record
        return self._run_transaction(save)

    def save_announcement(self, record):
        from .announcements import canonical_announcement
        key, record = canonical_announcement(record)
        def save(transaction):
            ref = self.announcements.document(key)
            if not ref.get(transaction=transaction).exists:
                transaction.set(ref, record)
            return key
        return self._run_transaction(save)

    @measured
    def list_announcements(self):
        return sorted((snapshot.id, snapshot.to_dict()) for snapshot in self.announcements.stream())

    def mutate_ai_usage(self, day: str, operation: str, transition: Callable) -> dict:
        def mutate(transaction):
            ref = self.ai_usage.document(f"{day}:{operation}")
            snapshot = ref.get(transaction=transaction)
            state = transition(snapshot.to_dict() if snapshot.exists else None)
            transaction.set(ref, {**state, "day": day, "operation": operation})
            return state
        return self._run_transaction(mutate)

    def list_ai_usage(self, day: str) -> dict[str, dict]:
        query = self.ai_usage.where(filter=FieldFilter("day", "==", day))
        return {
            snapshot.get("operation"): {
                key: value for key, value in snapshot.to_dict().items()
                if key not in {"day", "operation"}
            }
            for snapshot in query.stream()
        }

    def save_course_day_decision(self, key, decision):
        if decision not in {'class', 'off', 'auto'}:
            raise ValueError('invalid course-day decision')
        return self._run_transaction(lambda transaction:
            transaction.set(self.course_day_decisions.document(key), {'decision': decision}))

    def get_course_day_decision(self, key):
        value = self.course_day_decisions.document(key).get()
        return value.get('decision') if value.exists else 'auto'

    def freeze_exam_notice_plan(self, key, notices):
        def freeze(transaction):
            ref = self.exam_notice_plans.document(key)
            previous = ref.get(transaction=transaction)
            if previous.exists:
                return [[row['key'], row['text']] for row in previous.get('notices')]
            transaction.set(ref, {'notices': [{'key': item[0], 'text': item[1]} for item in notices]})
            return notices
        return self._run_transaction(freeze)

    def list_exams(self):
        return [snapshot.to_dict() for snapshot in self.exams.stream()]

    def mutate_calendar_sync(self, transition):
        def mutate(transaction):
            ref = self.meta.document("academic_calendar_sync")
            previous = ref.get(transaction=transaction)
            state = transition(previous.to_dict() if previous.exists else None)
            transaction.set(ref, state)
            return state
        return self._run_transaction(mutate)

    def save_calendar_snapshot(self, snapshot):
        from .calendar_snapshot import validate_snapshot
        snapshot = validate_snapshot(snapshot)
        def save(transaction):
            ref = self.meta.document("academic_calendar")
            previous = ref.get(transaction=transaction)
            if previous.exists and datetime.fromisoformat(previous.get("fetched_at")) > datetime.fromisoformat(snapshot["fetched_at"]):
                return previous.to_dict()
            transaction.set(ref, snapshot)
            return snapshot
        return self._run_transaction(save)

    def get_calendar_overrides(self):
        snapshot = self.meta.document("calendar_overrides").get(transaction=self._transaction.get())
        return snapshot.to_dict() if snapshot.exists else None

    def save_calendar_overrides(self, record):
        from .calendar_overrides import CalendarOverrides
        value = CalendarOverrides.from_record(record).to_record()
        self._run_transaction(lambda transaction: transaction.set(self.meta.document("calendar_overrides"), value))
        return value

    def get_assignment_scan_state(self):
        snapshot = self.meta.document("assignment_scan_state").get(transaction=self._transaction.get())
        return snapshot.to_dict() if snapshot.exists else None

    def save_assignment_scan_state(self, record):
        from .assignment_scan_state import AssignmentScanState
        value = AssignmentScanState.from_record(record).to_record()
        self._run_transaction(lambda transaction: transaction.set(self.meta.document("assignment_scan_state"), value))
        return value

    def _update_open_task(self, task_id: int, values: dict) -> bool:
        return self._update_open_tasks([task_id], values)

    def _update_open_tasks(self, task_ids: list[int], values: dict) -> bool:
        def update(transaction):
            updates = []
            for task_id in task_ids:
                reference = self.tasks.document(str(task_id))
                snapshot = reference.get(transaction=transaction)
                if not snapshot.exists or snapshot.get("status") != "open":
                    return False
                task_values = dict(values)
                if "due_at" in task_values and "timing" not in task_values:
                    timing = dict(snapshot.to_dict().get("timing") or {})
                    timing.pop("due_date", None)
                    task_values["timing"] = timing
                updates.append((reference, task_values))

                if "completed_at" not in values and "due_at" not in values:
                    continue
                linked = self.assignments.where(filter=FieldFilter("task_id", "==", task_id))
                for assignment in linked.stream(transaction=transaction):
                    data = assignment.to_dict()
                    if "completed_at" in values:
                        data["record"]["completed_at"] = values["completed_at"]
                    if "due_at" in values:
                        deadline = datetime.fromisoformat(values["due_at"]) if values["due_at"] else None
                        data["record"] = to_record(owner_deadline_edit(from_record(data["record"]), deadline))
                    updates.append((assignment.reference, data))

            for reference, data in updates:
                transaction.update(reference, data)
            return True

        active = self._transaction.get()
        return update(active) if active is not None else self._run_transaction(update)

    def complete_task(self, task_id: int, completed_at: datetime) -> bool:
        return self._update_open_task(task_id, {"status": "done", "completed_at": completed_at.isoformat()})

    def complete_tasks(self, task_ids: list[int], completed_at: datetime) -> bool:
        return self._update_open_tasks(task_ids, {"status": "done", "completed_at": completed_at.isoformat()})

    def confirm_assignment_deadline(self, task_id: int, deadline: datetime) -> bool:
        def confirm(transaction):
            linked = list(self.assignments.where(filter=FieldFilter("task_id", "==", task_id)).stream(transaction=transaction))
            ref = self.tasks.document(str(task_id))
            task = ref.get(transaction=transaction)
            if len(linked) != 1 or not task.exists or task.get("status") != "open":
                return False
            updated = set_deadline(from_record(linked[0].to_dict()["record"]), deadline, origin="owner")
            timing = dict(task.to_dict().get("timing") or {})
            timing.pop("due_date", None)
            transaction.update(linked[0].reference, {"record": to_record(updated)})
            transaction.update(ref, {"due_at": updated.deadline.isoformat(), "timing": timing})
            return True
        active = self._transaction.get()
        return confirm(active) if active is not None else self._run_transaction(confirm)

    def postpone_task(self, task_id: int, due_at: datetime) -> bool:
        return self._update_open_task(task_id, {"due_at": due_at.isoformat()})

    def edit_task(self, task_id: int, title: str, due_at: datetime | None, project: str | None, timing: dict | None = None) -> bool:
        return self._update_open_task(
            task_id,
            {"title": title, "due_at": due_at.isoformat() if due_at else None, "project": project,
             **({"timing": normalize_timing(timing, due_at)} if timing is not None else {})},
        )

    def clear_tasks(self) -> int:
        def clear(transaction):
            snapshots = list(self.tasks.stream(transaction=transaction))
            action_states = list(self.task_action_state.stream(transaction=transaction))
            for snapshot in snapshots:
                transaction.delete(snapshot.reference)
            for snapshot in action_states:
                transaction.delete(snapshot.reference)
            return len(snapshots)

        active = self._transaction.get()
        return clear(active) if active is not None else self._run_transaction(clear)

    @staticmethod
    def _decode_receipt(receipt: dict) -> dict:
        receipt = dict(receipt)
        if "messages" in receipt:
            receipt["messages"] = [dict(message) for message in receipt["messages"]]
        for message in receipt.get("messages", []):
            if isinstance(message.get("reply_markup"), str):
                message["reply_markup"] = json.loads(message["reply_markup"])
        return receipt

    def get_update(self, update_id: int) -> dict | None:
        reference = self.updates.document(str(update_id))
        active = self._transaction.get()
        snapshot = reference.get(transaction=active) if active is not None else reference.get()
        return self._decode_receipt(snapshot.to_dict()) if snapshot.exists else None

    def save_pending_task_edit(
        self, update_id: int, task_id: int, position: int, instruction: str, created_at: datetime
    ) -> None:
        reference = self.pending_task_edits.document(str(update_id))
        data = {
            "update_id": update_id,
            "task_id": task_id,
            "position": position,
            "instruction": instruction,
            "created_at": created_at.isoformat(),
        }
        active = self._transaction.get()
        if active is not None:
            active.set(reference, data)
        else:
            reference.set(data)

    def get_pending_task_edit(self, update_id: int) -> dict | None:
        active = self._transaction.get()
        snapshot = self.pending_task_edits.document(str(update_id)).get(transaction=active)
        return snapshot.to_dict() if snapshot.exists else None

    def delete_pending_task_edit(self, update_id: int) -> None:
        reference = self.pending_task_edits.document(str(update_id))
        active = self._transaction.get()
        if active is not None:
            active.delete(reference)
        else:
            reference.delete()

    def save_tag_alias(
        self, project: str, alias: str, existing_aliases: dict[str, str] | None = None
    ) -> None:
        reference = self.meta.document("tag_aliases")
        def save(transaction):
            if existing_aliases is None:
                snapshot = reference.get(transaction=transaction)
                aliases = snapshot.to_dict() if snapshot.exists else {}
            else:
                aliases = existing_aliases
            transaction.set(reference, {**aliases, project: alias})
        active = self._transaction.get()
        save(active) if active is not None else self._run_transaction(save)

    def list_tag_aliases(self) -> dict[str, str]:
        active = self._transaction.get()
        snapshot = self.meta.document("tag_aliases").get(transaction=active)
        return snapshot.to_dict() if snapshot.exists else {}

    def process_update(self, update_id: int, action: Callable[[], str | dict]) -> dict:
        def process(transaction):
            reference = self.updates.document(str(update_id))
            snapshot = reference.get(transaction=transaction)
            if snapshot.exists:
                return self._decode_receipt(snapshot.to_dict())
            output = action()
            if isinstance(output, str):
                receipt = {"reply": output, "delivered": False}
            else:
                messages = output["messages"]
                receipt = {
                    "reply": messages[0]["text"],
                    "delivered": False,
                    "messages": messages,
                    "delivered_count": 0,
                }
            stored = dict(receipt)
            if "messages" in receipt:
                # Serialize keyboards: Firestore rejects nested array values.
                stored["messages"] = [
                    {**message, "reply_markup": json.dumps(message["reply_markup"])}
                    if message.get("reply_markup") is not None else dict(message)
                    for message in receipt["messages"]
                ]
            transaction.create(reference, stored)
            return receipt

        return self._run_transaction(process)

    def mark_update_delivered(self, update_id: int) -> None:
        self.updates.document(str(update_id)).update({"delivered": True})

    def mark_update_message_delivered(self, update_id: int, delivered_count: int) -> None:
        reference = self.updates.document(str(update_id))
        snapshot = reference.get()
        if not snapshot.exists:
            return
        messages = snapshot.get("messages") or []
        reference.update({
            "delivered_count": delivered_count,
            "delivered": delivered_count >= len(messages),
        })

    def create_course_session(self, session: ProgressSession, *, create_tasks: bool = False) -> ProgressSession:
        """Create once by deterministic session id; retries return the existing value."""
        def create(transaction):
            reference = self.course_sessions.document(session.session_id)
            snapshot = reference.get(transaction=transaction)
            if snapshot.exists:
                return session_from_firestore(snapshot.to_dict())
            stored = session
            if create_tasks:
                task = self.create_task(
                    f"填寫{session.course_name}進度（{session.class_date:%m/%d}）", None,
                    session.course_name, datetime.now().astimezone())
                stored = replace(session, survey_task_id=task["id"])
            transaction.create(reference, session_to_firestore(stored))
            return stored

        return self._run_transaction(create)

    def get_course_session_by_survey_task(self, task_id: int) -> ProgressSession | None:
        query = self.course_sessions.where(filter=FieldFilter("survey_task_id", "==", task_id))
        return next((session_from_firestore(snapshot.to_dict()) for snapshot in query.stream()), None)

    def get_course_session_by_prompt(self, prompt_id: int) -> ProgressSession | None:
        query = self.course_sessions.where(
            filter=FieldFilter("prompt_message_id", "==", prompt_id)
        )
        active = self._transaction.get()
        snapshots = list(query.stream(transaction=active) if active is not None else query.stream())
        return session_from_firestore(snapshots[0].to_dict()) if len(snapshots) == 1 else None

    def record_course_reply(
        self, prompt_id: int, message_id: int, text: str, *, local_date=None,
        expire_prompt: bool = False,
    ) -> str | dict:
        """Read state and write progress inside the webhook receipt transaction."""
        def record(transaction):
            query = self.course_sessions.where(filter=FieldFilter("prompt_message_id", "==", prompt_id))
            snapshots = list(query.stream(transaction=transaction))
            if len(snapshots) != 1:
                return "這張卡片目前無法辨識。請用 /tasks 查看待辦，或用 /plan 查看最新規劃。"
            snapshot = snapshots[0]
            session = session_from_firestore(snapshot.to_dict())
            if is_no_change_reply(text):
                return "收到"
            if local_date is not None:
                expired = mark_missed_at_day_end(session, local_date=local_date)
                if expired != session:
                    transaction.update(snapshot.reference, session_to_firestore(expired))
                    return "這堂課的回覆期限已結束。進度未變更。"
            answered = accept_reply(session, reply_to_message_id=prompt_id,
                                    reply_message_id=message_id, text=text)
            if answered is None:
                return "這堂課已記錄或結束。進度未變更。"
            if session.survey_task_id is not None:
                task_ref = self.tasks.document(str(session.survey_task_id))
                survey = task_ref.get(transaction=transaction)
            if answered.report_kind is ProgressReportKind.UNKNOWN_SCOPE:
                self.create_task(
                    f"Check {session.course_key.replace('-', ' ').replace('operating systems', 'operating system')} {session.class_date:%m/%d} scope",
                    None, None, datetime.now().astimezone(),
                )
            if session.survey_task_id is not None:
                now = datetime.now().astimezone()
                if survey.exists and survey.get("status") == "open":
                    transaction.update(task_ref, {"status": "done", "completed_at": now.isoformat()})
            transaction.update(snapshot.reference, session_to_firestore(answered))
            return course_progress_receipt(answered, expire_prompt=expire_prompt)

        active = self._transaction.get()
        return record(active) if active is not None else self._run_transaction(record)

    def get_course_session(self, session_id: str) -> ProgressSession | None:
        snapshot = self.course_sessions.document(session_id).get()
        return session_from_firestore(snapshot.to_dict()) if snapshot.exists else None

    def list_pending_course_sessions(self) -> list[ProgressSession]:
        query = self.course_sessions.where(filter=FieldFilter("status", "in", ["pending", "reminded_once", "reminded_twice"]))
        return [session_from_firestore(snapshot.to_dict()) for snapshot in query.stream()]

    def list_answered_course_sessions(self) -> list[ProgressSession]:
        query = self.course_sessions.where(filter=FieldFilter("status", "==", "answered"))
        return sorted([session_from_firestore(snapshot.to_dict()) for snapshot in query.stream()],
                      key=lambda session: (session.class_date, session.session_id), reverse=True)

    def mutate_course_session(self, session_id: str, transition: Callable) -> ProgressSession:
        def mutate(transaction):
            reference = self.course_sessions.document(session_id)
            snapshot = reference.get(transaction=transaction)
            if not snapshot.exists:
                raise KeyError(session_id)
            updated = transition(session_from_firestore(snapshot.to_dict()))
            transaction.update(reference, session_to_firestore(updated))
            return updated
        return self._run_transaction(mutate)

    def save_course_session(self, session: ProgressSession) -> ProgressSession:
        def save(transaction):
            reference = self.course_sessions.document(session.session_id)
            snapshot = reference.get(transaction=transaction)
            if not snapshot.exists:
                raise KeyError(session.session_id)
            transaction.update(reference, session_to_firestore(session))
            return session

        return self._run_transaction(save)
