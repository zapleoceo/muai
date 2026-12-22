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
        # Правка прежней строки пишется именем инструмента, чей откат уже умеет `undo`:
        # он вернёт прежний текст или скрытие и откажет, если строку с тех пор меняли.
        tool = ("unhide_event" if outcome.unhidden
                else "update_event" if outcome.dedup_reason == "updated" else "remember")
        args, before, after = self.args, outcome.before, outcome.after
        if tool == "remember":
            after = {"content_text": self.args["text"].strip(), "deduped": outcome.deduped}
        else:
            args = {**args, "event_id": outcome.event_id, "via": "remember"}
        self.audit_id = await audit.record(
            s, client=self.client, tool=tool, args=args, kind="event",
            target_id=outcome.event_id, before=before, after=after)
