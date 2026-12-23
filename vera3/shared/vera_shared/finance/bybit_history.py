"""Насколько полна история Bybit в fin_transactions: состояние каждой ручки для тех, кто её читает."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import bindparam, text

from vera_shared.db.engine import get_session

State = Literal["complete", "reading", "refused", "unconfirmed", "not_read"]
LAG_MS = 3 * 3_600_000  # курсор всегда отстаёт на час перекрытия и на паузу между проходами


def endpoint_state(row: dict[str, Any]) -> State:
    """complete — всё до cursor_ms; unconfirmed — биржа отклонила страницу, конца списка никто не видел."""
    saved = json.loads(row["kv"]) if isinstance(row["kv"], str) else row["kv"] or {}
    if saved.get("gap"):
        return "unconfirmed"
    if row["ret_msg"] or row["ret_code"]:
        return "refused"
    attempt, cursor = row["last_attempt_at"], row["cursor_ms"]
    if attempt is None or cursor is None or saved.get("resume"):
        return "reading"
    behind = attempt.replace(tzinfo=UTC).timestamp() * 1000 - cursor
    return "reading" if behind > LAG_MS else "complete"


async def endpoint_states(scope: str, endpoints: list[str]) -> list[dict[str, Any]]:
    """through — по какой момент список прочитан целиком; None — полнота не подтверждена."""
    async with get_session() as s:
        rows = (await s.execute(text(
            "SELECT endpoint, cursor_ms, last_attempt_at, ret_code, ret_msg, kv FROM fin_sync_state"
            " WHERE source = 'bybit' AND scope = :scope AND endpoint IN :endpoints"
        ).bindparams(bindparam("endpoints", expanding=True)), {"scope": scope, "endpoints": endpoints})).mappings()
        known = {row["endpoint"]: dict(row) for row in rows}
    report = []
    for endpoint in endpoints:
        row = known.get(endpoint)
        state: State = endpoint_state(row) if row else "not_read"
        cursor = row["cursor_ms"] if row and state != "unconfirmed" else None
        through = datetime.fromtimestamp(cursor / 1000, UTC).isoformat() if cursor else None
        report.append({"endpoint": endpoint, "state": state, "through": through})
    return report


async def convert_coins(account_id: int) -> list[str]:
    async with get_session() as s:
        rows = await s.execute(text(
            "SELECT raw->>'fromCoin' AS coin FROM fin_transactions WHERE account_id = :account AND op_type = 'convert'"
            " UNION SELECT raw->>'toCoin' FROM fin_transactions WHERE account_id = :account AND op_type = 'convert'"
            " ORDER BY coin"), {"account": account_id})
        return [row.coin for row in rows if row.coin]


async def stored(hashes: list[str]) -> int:
    if not hashes:
        return 0
    async with get_session() as s:
        return int(await s.scalar(text(
            "SELECT count(*) FROM fin_transactions WHERE external_hash IN :hashes"
        ).bindparams(bindparam("hashes", expanding=True)), {"hashes": hashes}) or 0)
