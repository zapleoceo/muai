"""Сверка двойной записи KV → inbox_items по ключам и содержимому (T1 §10)."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select, text

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Kv
from vera_shared.db.models_inbox import InboxItemRow as Item

KINDS = ("inbox_receipt", "inbox_job")
_EVENT_ID = re.compile(r"[0-9]{1,18}")


def ref_kind(doc_id: str) -> str:
    return "event" if _EVENT_ID.fullmatch(doc_id) else "system"


def _expected(kind: str, body: Any) -> Any:
    # Срок аренды задания меняется на каждом захвате и в копию не идёт (миграция 091).
    if kind == "inbox_job" and isinstance(body, dict):
        return {k: v for k, v in body.items() if k != "due"}
    return body


async def parity() -> dict[str, dict[str, int]]:
    """По виду: документов KV, копий, точных совпадений, расхождений, пропусков и лишних копий."""
    async with get_session() as s:
        docs = (await s.execute(select(Kv.kind, Kv.id, Kv.body).where(Kv.kind.in_(KINDS)))).all()
        items = (
            await s.execute(select(Item.source_kind, Item.source_ref, Item.kv_receipt, Item.kv_job))
        ).all()
    copies = {"inbox_receipt": {}, "inbox_job": {}}
    for source_kind, ref, receipt, job in items:
        for kind, body in (("inbox_receipt", receipt), ("inbox_job", job)):
            if body is not None:
                copies[kind][(source_kind, ref)] = body
    out = {
        k: {"kv": 0, "tables": len(copies[k]), "matched": 0, "differ": 0, "missing": 0, "extra": 0}
        for k in KINDS
    }
    seen: dict[str, set] = {k: set() for k in KINDS}
    for kind, doc_id, body in docs:
        key = (ref_kind(doc_id), doc_id)
        stats = out[kind]
        stats["kv"] += 1
        seen[kind].add(key)
        if key not in copies[kind]:
            stats["missing"] += 1
        elif copies[kind][key] == _expected(kind, body):
            stats["matched"] += 1
        else:
            stats["differ"] += 1
    for kind in KINDS:
        out[kind]["extra"] = len(copies[kind].keys() - seen[kind])
    return out


# One statement, one snapshot: a decision written meanwhile cannot look like a mismatch.
_MISMATCHES = text("""
    WITH kv AS (
        SELECT kind, id, CASE WHEN kind = 'inbox_job' THEN body::jsonb - 'due' ELSE body::jsonb END AS body
        FROM console_studio_items WHERE kind IN ('inbox_receipt', 'inbox_job')
    ), items AS (
        SELECT 'inbox_receipt' AS kind, source_ref AS id, kv_receipt::jsonb AS body
        FROM inbox_items WHERE jsonb_typeof(kv_receipt::jsonb) = 'object'
        UNION ALL
        SELECT 'inbox_job', source_ref, kv_job::jsonb
        FROM inbox_items WHERE jsonb_typeof(kv_job::jsonb) = 'object'
    )
    SELECT kind, id, count(*) OVER () AS total
    FROM kv FULL JOIN items USING (kind, id)
    WHERE kv.body IS DISTINCT FROM items.body
    ORDER BY id DESC, kind LIMIT :limit
""")


async def mismatches(limit: int = 5) -> tuple[int, list[str]]:
    """How many documents differ from inbox_items in either direction, and a few of their keys. Postgres only."""
    async with get_session() as s:
        rows = (await s.execute(_MISMATCHES, {"limit": limit})).all()
    return (rows[0].total if rows else 0), [f"{row.kind}:{row.id}" for row in rows]
