"""Предложения Финансиста владельцу (миграция 108): создать, проверить, отклонить, снять, прочитать.

Финансист денежных фактов не пишет: ни оплату платежа плана, ни связь с чеком, ни объяснение.
Он предлагает; применяет владелец. Отклонённое (`reject`) помнится по (kind, key) и не создаётся снова.
Предложения о группе похожих операций — `suggestion_groups`, память о разобранном — `review_memory`.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from vera_shared.db.engine import get_session
from vera_shared.finance import auto_journal
from vera_shared.timeutil import utc_naive_now

from dashboard.console.financier.journal import naming
from dashboard.console.financier.tables import suggestions_table
from dashboard.console.studio_team import state as st

KINDS = ("plan_paid", "event_link", "explanation", "obligation", "question")


def fingerprint(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, default=str, sort_keys=True).encode()).hexdigest()[:32]


def _insert(s: Any) -> Any:
    return (pg_insert if s.bind.dialect.name == "postgresql" else sqlite_insert)(suggestions_table)


async def suggest(kind: str, key: str, payload: dict[str, Any], *, tx_id: int | None = None,
                  target_id: int | None = None, confidence: float | None = None) -> bool:
    """True — новое предложение. Повтор, отклонённое владельцем и занятые операция/платёж/чек — False."""
    if kind not in KINDS:
        raise ValueError(f"неизвестный вид предложения {kind!r}")
    async with st._use() as s:
        stmt = _insert(s).values(kind=kind, key=key[:200], tx_id=tx_id, target_id=target_id,
                                 payload=json.loads(json.dumps(payload, default=str)),
                                 confidence=confidence, status="open", created_at=utc_naive_now())
        result = await s.execute(stmt.on_conflict_do_nothing())
    return bool(result.rowcount)


async def available(kind: str, key: str, *, tx_id: int | None = None, target_id: int | None = None,
                    **_: Any) -> bool:
    """Примет ли хранилище такое предложение сейчас. Те же условия, что у `suggest` и `ask_owner`."""
    t = suggestions_table.c
    taken = (t.kind == kind) & (t.key == key[:200])
    if kind == "question":
        taken &= t.status != "open"
    elif kind == "plan_paid":
        taken |= (t.kind == kind) & (t.status != "rejected") & ((t.tx_id == tx_id) | (t.target_id == target_id))
    async with st._use() as s:
        return (await s.execute(select(t.id).where(taken).limit(1))).first() is None


async def spoken_for(kind: str, tx_id: int | None) -> bool:
    """Об операции уже открыто объяснение, а предлагается вопрос, или наоборот, либо она уже в общем вопросе.

    Предложение по тексту банка (`bank:`) не считается: его и вопрос рядом сверяет `bank_offers`, снять могут и его."""
    if kind not in ("question", "explanation") or tx_id is None:
        return False
    return any(row["kind"] != kind or row["key"] != str(tx_id) and "similar" in row["payload"]
               for row in await naming([tx_id]) if row["status"] == "open" and row["kind"] in ("question", "explanation")
               and not row["key"].startswith("bank:"))


async def apply(write: dict[str, Any]) -> None:
    """Сохранить предложение, которое модель выбрала во время разбора."""
    if await spoken_for(write["kind"], write.get("tx_id")):
        return
    if write["kind"] == "question":
        await ask_owner(write["tx_id"], write["payload"])
    else:
        await suggest(**write)


class Changed(LookupError):
    """Решение относилось бы не к тому, что владелец прочитал."""


def content_mark(row: dict[str, Any]) -> str:
    """Отпечаток всего, что владелец видит в предложении: о чём оно и что в нём сказано."""
    return fingerprint(*(row[name] for name in ("kind", "key", "tx_id", "target_id", "payload")))


async def reject(suggestion_id: int, by: str = "owner", *, seen: str | None = None,
                 check: Callable[[dict[str, Any]], Awaitable[None]] | None = None) -> bool:
    """Решение владельца «нет»: строка остаётся с `rejected`, поэтому её не предложат снова.

    `check` и сверка с `seen` (`content_mark` прочитанного) идут под блокировкой строки: ошибка — строка открыта."""
    t = suggestions_table.c
    async with get_session() as s:
        row = (await s.execute(select(suggestions_table).where(
            t.id == suggestion_id, t.status == "open").with_for_update())).mappings().first()
        if row is None:
            return False
        if check is not None:
            await check(dict(row))
        if seen is not None and content_mark(dict(row)) != seen:
            raise Changed(suggestion_id)
        await s.execute(update(suggestions_table).where(t.id == suggestion_id).values(
            status="rejected", decided_at=utc_naive_now(), decided_by=by[:64]))
        if row["key"].startswith(RULE_PREFIX):  # проход F5 мог записать правило, пока предложение было открыто
            await auto_journal.undo_in(s, row["tx_id"])
        elif row["key"].startswith((auto_journal.TRANSFER, "bank:")):  # или сам код
            named = row["payload"].get("tx_ids") or (row["payload"].get("similar") or {}).get("tx_ids", [])
            await auto_journal.lock_all(s, named)
            for tx_id in named:
                await auto_journal.undo_in(s, tx_id, by=(auto_journal.BY_CODE,))
        await s.commit()
    return True


async def ask_owner(tx_id: int, payload: dict[str, Any]) -> bool:
    """Keep one open question per transaction and preserve owner decisions."""
    async with st._use() as s:
        stmt = _insert(s).values(kind="question", key=str(tx_id), tx_id=tx_id, payload=payload,
                                 status="open", created_at=utc_naive_now())
        result = await s.execute(stmt.on_conflict_do_update(
            index_elements=["kind", "key"], set_={"payload": stmt.excluded.payload},
            where=suggestions_table.c.status == "open"))
        return bool(result.rowcount)


async def withdraw(kind: str, key: str) -> bool:
    """Снять одно открытое предложение. Решённое владельцем не меняется."""
    t = suggestions_table.c
    async with st._use() as s:
        return bool((await s.execute(delete(suggestions_table).where(
            t.kind == kind, t.key == key, t.status == "open"))).rowcount)


RULE_PREFIX = "owner_rule:"


async def rule_offer(tx_id: int, rule: dict[str, Any] | None) -> bool:
    """Операцию объясняет правило из ответа владельца — одно открытое предложение `explanation` со ссылкой на ответ.

    Ключ `owner_rule:<правило>:<операция>`: повтор ничего не добавляет, отклонённое не возвращается. Правило
    сменилось или отозвано — прежнее открытое предложение этой операции снимается. Решённые не меняются.
    True — создано новое.
    """
    t = suggestions_table.c
    key = f"{RULE_PREFIX}{rule['rule_id']}:{tx_id}" if rule and rule.get("source_ref") else ""
    async with st._use() as s:  # внутри записи движка — в той же транзакции, что и отметка разбора
        await s.execute(delete(suggestions_table).where(
            t.kind == "explanation", t.tx_id == tx_id, t.status == "open", t.key.startswith(RULE_PREFIX, autoescape=True),
            t.key != key))
        made = False
        if key:
            payload = json.loads(json.dumps({
                "explanation": rule["explanation"], "source": "owner_rule", "rule_id": rule["rule_id"],
                "version": rule["version"], "answer": rule["source_ref"], "answered_at": rule["answered_at"]},
                default=str))
            result = await s.execute(_insert(s).values(
                kind="explanation", key=key, tx_id=tx_id, payload=payload, confidence=1.0, status="open",
                created_at=utc_naive_now()).on_conflict_do_nothing())
            made = bool(result.rowcount)
    return made


async def open_list(limit: int = 100) -> list[dict[str, Any]]:
    async with get_session() as s:
        rows = await s.execute(select(suggestions_table).where(suggestions_table.c.status == "open")
                               .order_by(suggestions_table.c.id.desc()).limit(limit))
        return [dict(r) for r in rows.mappings()]


async def open_with(kind: str, prefix: str, *, after: int, limit: int) -> list[dict[str, Any]]:
    """Открытые предложения вида, чей ключ начинается с `prefix`, от старых к новым, после номера `after`."""
    t = suggestions_table.c
    async with get_session() as s:
        found = await s.execute(select(suggestions_table).where(
            t.status == "open", t.kind == kind, t.key.startswith(prefix), t.id > after).order_by(t.id).limit(limit))
        return [dict(r) for r in found.mappings()]


async def count(kind: str | None = None) -> int:
    found = await open_list(1000)
    return sum(1 for r in found if kind in (None, r["kind"]))
