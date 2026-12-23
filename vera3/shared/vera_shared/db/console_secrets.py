"""Чтение зашифрованных секретов пульта: нужно и пульту, и mcp."""
from __future__ import annotations

from datetime import datetime

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleSecretRow


async def read(name: str) -> tuple[str, datetime] | None:
    async with get_session() as s:
        row = await s.get(ConsoleSecretRow, name)
        if row is None or row.value_enc is None or row.verified_at is None:
            return None
        return row.value_enc, row.verified_at
