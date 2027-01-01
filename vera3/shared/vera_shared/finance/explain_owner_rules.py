"""Правила владельца (миграции 106, 128, 133, 139): чтение, история, отзыв и сужение до счёта ответа."""

from __future__ import annotations

from sqlalchemy import DateTime, text

from vera_shared.db.engine import get_session
from vera_shared.finance import auto_journal
from vera_shared.finance.auto_journal import columns as _columns
from vera_shared.finance.explain_rules import OwnerRule
from vera_shared.timeutil import utc_naive_now

LEARNED = ("exact", "account_id", "rule_key", "version", "source_ref", "answered_at", "superseded_by", "revoked_at")
_READ = "id, pattern, explanation, direction, currency"
_READ_LEARNED = ", exact, account_id, version, source_ref, answered_at, revoked_at, superseded_by, archived"
_TIMES = {"answered_at": DateTime(), "revoked_at": DateTime()}
_LATER = ("op_type", "narrowed", "auto_from")  # колонки миграций 133 и 139


async def _learning(s) -> bool:
    """Миграция 128 накатана: правило может хранить ответ владельца, версию и отзыв."""
    return set(LEARNED) <= await _columns(s, "fin_explain_rules")


async def _kinds(s) -> bool:
    """Миграция 133 накатана: правило помнит вид операции."""
    return "op_type" in await _columns(s, "fin_explain_rules")


async def learning_ready() -> bool:
    async with get_session() as s:
        return await _learning(s)


def _rule(r) -> OwnerRule:
    m = r._mapping
    if "exact" not in m:
        return OwnerRule(m["id"], m["pattern"], m["explanation"], m["direction"], m["currency"])
    return OwnerRule(m["id"], m["pattern"], m["explanation"], m["direction"], m["currency"], exact=bool(m["exact"]),
                     account_id=m["account_id"], version=int(m["version"] or 1), source_ref=m["source_ref"],
                     answered_at=m["answered_at"], revoked_at=m["revoked_at"], op_type=m.get("op_type"),
                     narrowed=bool(m.get("narrowed", True)), auto_from=m.get("auto_from"))


async def _read(where: str, *, learned_only: bool = False) -> list:
    async with get_session() as s:
        if not await _columns(s, "fin_explain_rules"):  # без миграции 106 правил нет, письма банка проводятся и так
            return []
        if not await _learning(s):
            return [] if learned_only else (await s.execute(text(
                f"SELECT {_READ} FROM fin_explain_rules WHERE {where}"))).all()
        present = await _columns(s, "fin_explain_rules")
        kind = "".join(f", {name}" for name in _LATER if name in present)
        times = {**_TIMES, **({"auto_from": DateTime()} if "auto_from" in present else {})}
        return (await s.execute(text(f"SELECT {_READ}{_READ_LEARNED}{kind} FROM fin_explain_rules WHERE {where} ORDER BY id")
                                .columns(**times))).all()


async def rules() -> list[OwnerRule]:
    """Действующие правила. Отозванные и заменённые более поздним ответом лежат в истории с archived."""
    return [_rule(r) for r in await _read("NOT archived")]


async def revoked() -> list[OwnerRule]:
    """Отозванные владельцем правила с моментом отзыва: по ним очередь один раз возвращает их операции."""
    return [_rule(r) for r in await _read("revoked_at IS NOT NULL", learned_only=True)]


async def revoke_rule(rule_id: int) -> bool:
    """Отзыв владельца: правило перестаёт объяснять операции, строка с ответом и версией остаётся в истории.

    Что код записал по нему сам (миграция 139), снимается в той же транзакции и остаётся в журнале `auto_journal`.
    Правило, заменённое более поздним ответом, тоже можно отозвать: его записи снимаются так же."""
    async with get_session() as s:
        learned = await _learning(s)
        stamp, live = (", revoked_at = :now", "revoked_at IS NULL AND (NOT archived OR superseded_by IS NOT NULL)"
                       ) if learned else ("", "NOT archived")
        result = await s.execute(text(f"UPDATE fin_explain_rules SET archived = true{stamp} WHERE id = :i AND {live}"),
                                 {"i": rule_id, "now": utc_naive_now()})
        if result.rowcount == 1:
            await auto_journal.withdraw_rule(s, f"owner_rule:{rule_id}")
        await s.commit()
    return result.rowcount == 1


async def narrow_rule(rule_id: int, narrowed: bool = True) -> bool:
    """Решение владельца о действующем правиле из ответа: только счёт из ответа (`narrowed`) или любой свой счёт.

    Сужение снимает записанное кодом на других счетах, расширение действует только на операции после него.
    False — правила нет, оно не из ответа или хранилище без миграции 139 (тогда правило и так только для своего счёта)."""
    async with get_session() as s:
        if not await auto_journal.ready(s):
            return False
        result = await s.execute(text(
            "UPDATE fin_explain_rules SET auto_from = CASE WHEN narrowed AND NOT :n THEN :now ELSE auto_from END,"
            " narrowed = :n WHERE id = :i AND NOT archived AND source_ref IS NOT NULL"),
            {"n": narrowed, "i": rule_id, "now": utc_naive_now()})
        if narrowed and result.rowcount == 1:
            await auto_journal.withdraw_rule(s, f"owner_rule:{rule_id}", other_accounts=True)
        await s.commit()
    return result.rowcount == 1


async def rule_history(limit: int = 200) -> list[dict]:
    """Правила из ответов владельца, свежие сверху: действующие, заменённые и отозванные."""
    found = await _read("source_ref IS NOT NULL", learned_only=True)
    out = []
    for r in sorted(found, key=lambda r: r.id, reverse=True)[:limit]:
        state = "revoked" if r.revoked_at else "superseded" if r.archived else "active"
        out.append({"id": r.id, "recipient": r.pattern, "explanation": r.explanation, "direction": r.direction,
                    "currency": r.currency, "account_id": r.account_id, "version": r.version,
                    "op_type": r._mapping.get("op_type"), "source_ref": r.source_ref, "answered_at": r.answered_at, "revoked_at": r.revoked_at,
                    "superseded_by": r.superseded_by, "state": state,
                    "narrowed": bool(r._mapping.get("narrowed", True))})
    return out
