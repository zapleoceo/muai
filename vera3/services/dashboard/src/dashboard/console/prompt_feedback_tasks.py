"""Reads Office cards: the owner's decisions and answers, kept only when every linked source is eligible."""
from __future__ import annotations

from sqlalchemy import and_, select
from vera_shared.db.models_room import RoomTaskAnswerRow as Answer
from vera_shared.db.models_room import RoomTaskEventRow as Change
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.llm.employee_roles import ROLE_BY_TOOL, ROLES
from vera_shared.office.intake_common import office_room
from vera_shared.office.question_route import jira_only
from vera_shared.room.owner_actions import OWNER_DEFAULT_REASON
from vera_shared.room.personal import is_personal

from dashboard.console.prompt_feedback_inbox import _eligible
from dashboard.console.prompt_feedback_refusals import _refusals
from dashboard.console.prompt_feedback_rows import (
    OVERRIDE,
    _row,
    _source_ids,
    _task_link,
    _topics,
)

_CHANGES = {
    "cancelled": "Отмена", "unblocked": "Продолжение", "resumed": "Возобновление",
    "paused": "Пауза", "question_closed": "Закрытие вопроса", "metadata_updated": "Изменение задачи",
    "watchdog_action": "Решение по ожиданию", "wait_resolved": "Снятие ожидания",
    "recovered": "Восстановление", "start_approved": "Разрешение продолжить",
}
_OVERRIDE_LABEL = "Владелец изменил решение диспетчера"
# Cards the dispatcher opened itself. Its later choices are service events; a human change is the owner's.
_DISPATCHER_AUTHOR = "office_dashboard"
_OVERRIDES = ("cancelled", "metadata_updated")


async def _tasks(db, start, end):
    room = office_room()
    rows = []
    links = {}
    changes = await db.execute(select(Change.id, Change.task_id, Change.at, Change.kind,
                                       Change.text, Change.data, Task.project, Task.title, Task.refs,
                                       Task.created_by, Task.personal)
        .join(Task, and_(Task.room == Change.room, Task.task_id == Change.task_id))
        .where(Change.room == room, Change.agent == "owner", Change.at >= start, Change.at < end,
               Change.kind.in_((*_CHANGES, "answered")),
               (Change.source_kind == "human") | (Change.kind == "answered")).order_by(Change.id))
    ignored, seen = set(), set()
    for change in changes:
        ident, task, at, kind, text, data, project, title, refs, creator, _ = change
        if (data or {}).get("via_mcp"):
            ignored.add(data.get("answer_id"))
            continue
        # A personal card gives nothing: not its decisions, not that they happened.
        if kind == "answered" or inbox_project_key(project) in {"sim", "veranda"} or is_personal(change):
            continue
        # One owner "continue" can write resumed + unblocked for the same card.
        signature = task, at, text
        if kind == "unblocked" and signature in seen:
            continue
        if kind == "resumed":
            seen.add(signature)
        links[f"task-{ident}"] = _source_ids(task, refs)
        said = "" if text == OWNER_DEFAULT_REASON else text
        if creator == _DISPATCHER_AUTHOR and kind in _OVERRIDES:
            # Only the kind of change and a topic from the closed list: never the owner's words.
            rows.append(_row(f"task-{ident}", at, OVERRIDE, project, "dispatcher",
                             f"{_OVERRIDE_LABEL} · {_topics(title or '')}".strip(" ·"),
                             f"{_OVERRIDE_LABEL} · {_CHANGES[kind]} · {_topics(said or '')}".strip(" ·"),
                             _task_link(room, task)))
            continue
        rows.append(_row(f"task-{ident}", at, kind, project, "pm",
                         _CHANGES[kind] + " · " + _topics(title or ""), said or _CHANGES[kind], _task_link(room, task)))
    query = (select(Answer.id, Answer.answered_at, Answer.text, Question.task_id, Question.question,
                    Question.asked_by, Task.project, Task.refs, Task.paths, Task.personal)
             .join(Question, Question.qid == Answer.qid)
             .join(Task, and_(Task.room == Question.room, Task.task_id == Question.task_id))
             .where(Question.room == room, Answer.answered_by == "owner",
                    Answer.answered_at >= start, Answer.answered_at < end))
    for row in await db.execute(query):
        ident, at, text, task, question, asker, project, refs, _, _ = row
        if (ident in ignored or jira_only(row) or inbox_project_key(project) in {"sim", "veranda"}
                or asker == "nightly-analyst" or is_personal(row)):
            continue
        agent = asker if asker in ROLES or asker in ROLE_BY_TOOL else "pm"
        links[f"answer-{ident}"] = _source_ids(task, refs)
        rows.append(_row(f"answer-{ident}", at, "answer", project, agent,
                         "Вопрос по задаче · " + _topics(question), text, _task_link(room, task)))
    rows.extend(await _refusals(db, room, start, end, links))
    ids = sorted({i for refs in links.values() for i in refs if i})
    eligible = await _eligible(db, ids)
    return [row for row in rows if links[row["id"]] <= eligible.keys()]
