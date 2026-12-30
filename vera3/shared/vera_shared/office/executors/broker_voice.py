"""A completed answer-only run may finish its verified listener card under the executor lease."""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.office.executors.broker_progress import MAX_FINAL_CHARS, RunOutcome
from vera_shared.office.executors.broker_run_state import ActiveRun
from vera_shared.office.question_route import jira_only
from vera_shared.room import qa
from vera_shared.room.office_report import owner_result_text
from vera_shared.voice_help.policy import AGENT, help_room, source_trusted

PREFIX = "OWNER_RESULT: "


def voice_answer(run: ActiveRun, outcome: RunOutcome) -> str | None:
    if (run.room != help_room() or not run.task_id.startswith("help-")
            or run.stale or run.rework or run.pr or run.ci or run.stop_asked
            or outcome.kind != "completed" or outcome.incomplete
            or not run.published or run.published.get("branch") or run.published.get("error_class")
            or run.published.get("files") or run.publishing
            or len(outcome.detail) >= MAX_FINAL_CHARS
            or not outcome.detail.startswith(PREFIX)):
        return None
    try:
        return owner_result_text(outcome.detail.removeprefix(PREFIX))
    except ValueError:
        return None


async def bind_voice_result(db: AsyncSession, card: RoomTaskRow, run: ActiveRun,
                            answer: str) -> str | None:
    command_id = run.task_id.removeprefix("help-")
    refs = [r.get("ref") for r in card.refs or [] if r.get("kind") == "voice_command"]
    if (card.created_by != AGENT or refs != [command_id] or jira_only(card)
            or await qa.latest(db, card)):
        return None
    command = await db.get(VoiceCommandRow, command_id, with_for_update=True)
    if (not command or command.task_id != card.task_id
            or not source_trusted(command.confidence, command.source)):
        return None
    command.source = {**(command.source or {}), "broker_result_run": run.run_id}
    return answer
