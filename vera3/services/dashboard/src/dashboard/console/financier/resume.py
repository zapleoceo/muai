"""Checkpoints for the single F8 worker. Never persist messages, answers or tool arguments."""
from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, select
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Doc
from vera_shared.llm.agent_registry import CATALOG, get_agent
from vera_shared.llm.broker_errors import BrokerJobPending
from vera_shared.llm.redact_boundary import redact_messages
from vera_shared.timeutil import utc_naive_now

from dashboard.console.financier.handoff import Handoff, unfinished
from dashboard.console.financier.suggestions import fingerprint
from dashboard.console.studio_team import repo

KIND = "finance_broker_job"
BACKLOG = "financier-backlog"
TIMEOUT = timedelta(minutes=30)
POLL_SECONDS = 15
_PREVIOUS_QUEUE = "agent.office"
_CLOCK = re.compile(r"^Сейчас \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00\.\n(?=Событие \()")


class _PollExpired(TimeoutError):
    """Record a failed attempt but retain the job ID to prevent duplicate charges."""


class Deferred(Exception):
    """No terminal result. Do not consume a failure attempt."""


async def forget(subject: str) -> None:
    async with get_session() as db:
        await db.execute(delete(Doc).where(Doc.kind == KIND, Doc.id == subject))


async def pending_transactions(workflow: str | None = None) -> list[int]:
    """Незавершённые операции очереди старых (`workflow=BACKLOG`) либо всех остальных проходов."""
    async with get_session() as db:
        rows = await db.execute(select(Doc.id, Doc.body).where(Doc.kind == KIND, Doc.id.like("tx:%")))
        found = [int(key[3:]) for key, body in rows if key[3:].isdecimal() and not body.get("expired")
                 and (body.get("workflow") == BACKLOG) == (workflow == BACKLOG)]
    return list(dict.fromkeys([*found, *await unfinished(backlog=workflow == BACKLOG)]))


def _stable(messages: list[dict]) -> list[dict]:
    # H2 attaches the current time on each pass. All business timestamps remain significant.
    system, event, *history = messages
    return [system, {**event, "content": _CLOCK.sub("", event["content"])}, *history]


@dataclass
class Broker:
    send: Callable[..., Awaitable]
    capability: str
    workflow: str
    subject: str = ""
    context: str = ""
    steps: list[dict[str, Any]] = field(default_factory=list)
    index: int = 0

    async def _save(self, *, expired: bool = False) -> None:
        async with get_session() as db:
            await repo.upsert(db, KIND, self.subject, {"steps": self.steps, "workflow": self.workflow, "expired": expired,
                                                       "capability": self.capability})

    async def __call__(self, messages: list[dict]) -> tuple[str, dict]:
        options = {"agent": "finance", "messages": redact_messages(messages), "capability": self.capability,
                   "response_format": {"type": "json_object"}, "max_tokens": 800, "temperature": 0,
                   "workflow": self.workflow, "queue": CATALOG["finance"][2], "require_queue": True}
        if self.workflow == BACKLOG:
            options["free_only"] = True  # Брокер не возьмёт платный ключ ни на одном шаге и ни в одном повторе
        if not self.subject:
            return await self.send(**options)
        version = (await get_agent("finance", runtime=True))["version"]
        stable = {**options, "messages": _stable(options["messages"])}
        signature = fingerprint(self.subject, self.context, version, stable)
        i = self.index
        if i and self.steps and self.steps[0]["version"] != version:
            await forget(self.subject)
            raise Deferred
        old = self.steps[i] if i < len(self.steps) else {}
        legacy = False
        if old and old["signature"] != signature:
            # A queue-only change can still use the saved result, but must not replace its job.
            legacy = old["signature"] == fingerprint(
                self.subject, self.context, version, {**stable, "queue": _PREVIOUS_QUEUE},
            )
            if not legacy:
                del self.steps[i:]
                old = {}
        now = utc_naive_now()
        started = datetime.fromisoformat(old["started"]) if old else now
        final_poll = i + 1 == len(self.steps) and now - started >= TIMEOUT

        async def submitted(job_id: int | str, prompt_version: str) -> None:
            if str(version) != prompt_version:
                await forget(self.subject)
                raise Deferred
            self.steps[i:] = [{"id": job_id, "signature": signature, "version": version,
                               "started": started.isoformat()}]
            await self._save()

        try:
            if final_poll:
                # A slow job may have completed while the worker was stopped. Never POST on this path.
                try:
                    async with asyncio.timeout(8):
                        response = await self.send(**options, poll_deadline_s=1,
                                                   resume_job_id=old["id"], resume_only=True)
                except (BrokerJobPending, TimeoutError):
                    await self._save(expired=True)
                    raise _PollExpired from None
            else:
                response = await self.send(**options, poll_deadline_s=POLL_SECONDS,
                                           resume_job_id=old.get("id"), resume_only=legacy, on_submitted=submitted)
        except BrokerJobPending as pending:
            if i >= len(self.steps) or self.steps[i]["id"] != pending.job_id:
                await submitted(pending.job_id, str(version))
            raise Deferred from None
        if (await get_agent("finance", runtime=True))["version"] != version:
            await forget(self.subject)
            raise Deferred
        self.index += 1
        return response

    async def tool(self, invoke: Callable[[], Awaitable], name: str) -> Any:
        # Read tools are re-evaluated. Their output is part of the next step's fingerprint.
        # Mutations are unique suggestions. Preserve the original boolean response on replay.
        if not self.subject or not (name.startswith("suggest.") or name == "owner.ask") or self.index > len(self.steps):
            return await invoke()
        step = self.steps[self.index - 1]
        if "inserted" in step:
            return step["inserted"]
        value = await invoke()
        if type(value) is bool:
            step["inserted"] = value
            await self._save()
        return value


@asynccontextmanager
async def checkpoint(ask: Any, subject: str, context: str):
    if isinstance(ask, Handoff):
        # The engine asks again by itself. The job of the switched off pass is no longer waited for.
        try:
            yield ask
        except Deferred:
            await forget(subject)
            raise
        await forget(subject)
        return
    if not isinstance(ask, Broker):
        yield ask
        return
    async with get_session() as db:
        saved = await repo.get_body(db, KIND, subject, lock=False) or {}
    # A nightly job can finish in the next daily pass. Keep its original queue parameters.
    # The backlog never inherits another pass's job: it would lose free_only and leave the backlog's own queue.
    job = {} if ask.workflow == BACKLOG and saved.get("workflow") != BACKLOG else saved
    bound = Broker(ask.send, job.get("capability", ask.capability), job.get("workflow", ask.workflow),
                   subject, context, job.get("steps", []))
    try:
        yield bound
    except (Deferred, _PollExpired):
        raise
    except Exception:
        if saved or bound.steps:
            await forget(subject)
        raise
    else:
        if saved or bound.steps:
            await forget(subject)
