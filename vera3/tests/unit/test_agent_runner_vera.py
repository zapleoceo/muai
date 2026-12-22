"""Реализация Веры проходит общий контрактный набор AgentRunner (agent_runner_contract.py)."""
from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent_runner_contract import (
    CASES,
    SUITE_VERSION,
    ModelCall,
    ScriptedModel,
    suite_digest,
)
from vera_shared.office.agents.vera_runner import VeraAgentRunner
from vera_shared.office.ports.agent_runner import AgentRunner
from vera_shared.office.ports.model_gateway import (
    Completed,
    Completion,
    Failed,
    ModelInfo,
    QuotaWait,
)

DOCS = Path(__file__).resolve().parents[2] / "docs" / "office-agents.md"


class ScriptedGateway:
    """ModelGateway, отвечающий по сценарию набора и записывающий каждый вызов."""

    def __init__(self, scripted: ScriptedModel) -> None:
        self.scripted = scripted

    async def complete(self, model: str, completion: Completion,
                       ) -> Completed | QuotaWait | Failed:
        self.scripted.calls.append(ModelCall(
            model=model, priority=completion.priority, deadline_s=completion.deadline_s,
            json_schema=completion.json_schema,
            messages=tuple(completion.request["messages"])))
        reply = self.scripted.reply
        if reply.kind == "hang":
            await asyncio.sleep(30)
        if reply.kind == "quota":
            return QuotaWait(retry_at=datetime(2026, 12, 13, tzinfo=UTC), reason="weekly cap")
        if reply.kind == "fail":
            return Failed(reason="broker down", retryable=True)
        return Completed(output=reply.value, model=model, job_id="job-1")

    async def catalog(self) -> tuple[ModelInfo, ...]:
        return (ModelInfo(model="codex-sub", subscription=True, lanes=("interactive", "batch")),)

    async def quota(self) -> dict[str, dict]:
        return {}


def make_vera(scripted: ScriptedModel) -> VeraAgentRunner:
    return VeraAgentRunner(gateway=ScriptedGateway(scripted))


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES, ids=[c.__name__ for c in CASES])
async def test_vera_runner_passes_the_shared_suite(case, sqlite_db):
    await case(make_vera)


def test_vera_runner_is_the_port():
    from agent_runner_contract import Reply
    assert isinstance(make_vera(ScriptedModel(Reply("fail"))), AgentRunner)


def test_suite_version_and_digest_are_published_for_sim():
    """SIM копирует набор дословно: версия и digest в доке — то, с чем SIM сверяется."""
    doc = DOCS.read_text(encoding="utf-8")
    assert f"`{SUITE_VERSION}`" in doc
    assert re.search(rf"`{suite_digest()}`", doc), suite_digest()
