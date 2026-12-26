"""Compares equal windows before and after an accepted change. Counts only, no texts."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import String, and_, case, cast, literal_column, null, select, union_all
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskAnswerRow as Answer
from vera_shared.db.models_room import RoomTaskEventRow as Change
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.office.intake_common import office_room
from vera_shared.timeutil import utc_naive_now

from dashboard.console.prompt_feedback_rows import QA_REJECTED, _utc

EFFECT_WINDOW = timedelta(days=7)
EFFECT_MIN = 5
LITTLE = "Мало данных: вывода нет"


async def _facts(start, end):
    """One read for every window: card activity, ОТК verdicts and owner-answered questions, no texts."""
    room = office_room()
    verdict = Change.kind.in_(("qa_passed", QA_REJECTED))
    changes = (select(literal_column("'change'").label("tag"), Change.at.label("at"), Change.task_id.label("task"),
                      Task.project.label("project"), case((verdict, Change.kind), else_=null()).label("verdict"),
                      case((verdict, Change.data["review"].as_string()), else_=null()).label("review"))
               .join(Task, and_(Task.room == Change.room, Task.task_id == Change.task_id))
               .where(Change.room == room, Change.at >= start, Change.at < end, Change.kind != "heartbeat"))
    asked = (select(literal_column("'question'"), Question.asked_at, Question.task_id, Task.project,
                    cast(null(), String), cast(null(), String))
             .join(Answer, Answer.qid == Question.qid)
             .join(Task, and_(Task.room == Question.room, Task.task_id == Question.task_id))
             .where(Question.room == room, Question.asked_at >= start, Question.asked_at < end,
                    Question.asked_by != "nightly-analyst", Answer.answered_by == "owner"))
    async with get_session() as db:
        rows = await db.execute(union_all(changes, asked))
        return [(tag, _utc(datetime.fromisoformat(at) if isinstance(at, str) else at), *rest)
                for tag, at, *rest in rows]


def _shares(facts, start, end, project):
    """Counts only: active Office cards, the ones with an owner-answered question, ОТК verdicts."""
    cards, questions, judged = set(), set(), []
    for tag, at, task, value, verdict, review in facts:
        key = inbox_project_key(value)
        if not start <= at < end or key in {"sim", "veranda"} or project is not None and key != project:
            continue
        if tag == "question":
            questions.add(task)
            continue
        cards.add(task)
        if verdict and review:
            judged.append(verdict)
    cards |= questions
    return {"cards": len(cards), "asked": len(questions),
            "reviews": len(judged), "rejected": judged.count(QA_REJECTED)}


def _compare(before, after, part, whole):
    if before[whole] < EFFECT_MIN or after[whole] < EFFECT_MIN:
        return {"before": None, "after": None, "text": LITTLE}
    # Whole percents: the only rounding, so the text here and the console show the same number.
    shares = [round(side[part] / side[whole], 2) for side in (before, after)]
    return {"before": shares[0], "after": shares[1],
            "text": f"До {shares[0]:.0%} из {before[whole]}, после {shares[1]:.0%} из {after[whole]}"}


async def effects(changes: list[tuple[datetime, str | None]], *, now: datetime | None = None) -> list[dict]:
    """Equal windows before and after each accepted change, in one read. It measures the scope, not the cause."""
    now = _utc(now or utc_naive_now())
    plans = []
    for at, project in changes:
        at = _utc(at)
        plans.append((at, min(EFFECT_WINDOW, max(now - at, timedelta(0))),
                      inbox_project_key(project) if project else None))
    windows = [(at - span, at + span) for at, span, _ in plans if span > timedelta(0)]
    facts = await _facts(min(w[0] for w in windows), max(w[1] for w in windows)) if windows else []
    result = []
    for at, span, key in plans:
        before = after = {"cards": 0, "asked": 0, "reviews": 0, "rejected": 0}
        if span > timedelta(0):
            before, after = _shares(facts, at - span, at, key), _shares(facts, at, at + span, key)
        result.append({"days": round(span / timedelta(days=1), 1), "project": key, "before": before, "after": after,
                       "questions": _compare(before, after, "asked", "cards"),
                       "rejections": _compare(before, after, "rejected", "reviews")})
    return result


async def effect(at: datetime, *, project: str | None = None, now: datetime | None = None) -> dict:
    """The same for one accepted change."""
    return (await effects([(at, project)], now=now))[0]
