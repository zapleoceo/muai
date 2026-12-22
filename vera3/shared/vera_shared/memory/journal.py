"""Журнал записи фактов: одна запись `mcp_audit` на каждую правку памяти, в той же транзакции."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.journal import audit
from vera_shared.memory.remember import RememberOutcome


@dataclass
class FactJournal:
    """`on_written` для `remember_fact`; после записи `audit_id` — номер для `undo`."""

    client: str
    args: dict[str, Any]
    audit_id: int | None = None

    async def __call__(self, s: AsyncSession, outcome: RememberOutcome) -> None:
        if outcome.dedup_reason == "updated":
            # Обновление похожей записи откатывается как update_event: undo вернёт прежний текст.
            self.audit_id = await audit.record(
                s, client=self.client, tool="update_event",
                args={**self.args, "event_id": outcome.event_id, "via": "remember"}, kind="event",
                target_id=outcome.event_id, before=outcome.before, after=outcome.after)
            return
        self.audit_id = await audit.record(
            s, client=self.client, tool="remember", args=self.args, kind="event",
            target_id=outcome.event_id, before=None,
            after={"content_text": self.args["text"].strip(), "deduped": outcome.deduped})
