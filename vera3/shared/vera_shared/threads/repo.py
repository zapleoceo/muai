"""Encrypted Threads credentials in console_secrets, with revocation fencing."""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleSecretRow
from vera_shared.hub.secrets import seal, unseal
from vera_shared.timeutil import utc_naive_now

APP = "threads_app"
GRANT = "threads_grant"


async def snapshot(name: str) -> tuple[int, dict[str, Any] | None]:
    async with get_session() as session:
        row = await session.get(ConsoleSecretRow, name)
        if row is None:
            return 0, None
        return row.generation, json.loads(unseal(row.value_enc)) if row.value_enc else None


async def swap(name: str, expected: int, value: dict[str, Any] | None, *,
               app_version: int | None = None) -> bool:
    encrypted = seal(json.dumps(value)) if value is not None else None
    now = utc_naive_now()
    async with get_session() as session:
        if app_version is not None:
            app = await session.get(ConsoleSecretRow, APP, with_for_update=True)
            if app is None or app.generation != app_version:
                return False
        result = await session.execute(update(ConsoleSecretRow).where(
            ConsoleSecretRow.name == name, ConsoleSecretRow.generation == expected,
        ).values(value_enc=encrypted, generation=expected + 1, verified_at=now, updated_at=now))
        if not result.rowcount:
            if expected:
                return False
            session.add(ConsoleSecretRow(name=name, value_enc=encrypted, generation=1,
                                         verified_at=now, updated_at=now))
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            return False
        return True
