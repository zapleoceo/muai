"""Ответ владельца становится правилом для таких же операций. Запись только через `explain_repo.add_rule`.

Источник правила — только то, что написал сам владелец: ответ в ленте (`feed.classify`, в операции
`explained_by='owner'`) или его ручная правка объяснения (`owner_edit`, `edited_by_owner`). Объяснения модели,
правил и F5 источником не бывают. Условие правила — точный получатель операции целиком и её подтверждённый счёт
(`refs`), направление и валюта. Нет получателя или он не помещается в правило — правила нет.

Шаг ничего не пишет в проводки, платежи и обязательства и не зависит от `FINANCE_EXPLAIN`. Повтор ничего не
добавляет: ответ узнаётся по ссылке `source_ref`, такое же действующее правило второй раз не пишется. Возврат
операций в разбор отдельной записи не требует: его вычисляет очередь (`backlog_queue._by_rules`) по времени
правила, отзыва и разбора, поэтому сбой между записью правила и проходом ничего не теряет.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import DateTime, Numeric, bindparam, text
from vera_shared.db.engine import get_session
from vera_shared.finance.explain_repo import OWNER_ANSWER
from vera_shared.inbox.finance_source import POSTINGS

from dashboard.console.financier import deps_plan
from dashboard.console.financier.deps import has_table, rows

log = logging.getLogger(__name__)

LIMIT = 100  # новых правил за проход: остальные ответы — в следующем
# Только подтверждённые счета владельца (личный контур) и только операции с названным получателем.
_WHERE = " WHERE a.provider_ref IN :refs AND t.op_type IN :kinds AND t.counterparty_raw IS NOT NULL"
_FROM = f"FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id{_WHERE}"


def _naive(at: datetime) -> datetime:
    return at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo else at


async def _answers(refs: set[str]) -> list[dict[str, Any]]:
    """Явные ответы владельца в личном контуре, старые первыми: более поздний ответ заменит более ранний."""
    fields = "t.id, t.account_id, t.amount, t.currency, t.counterparty_raw"
    queries = {"tx": f"SELECT {fields}, t.explanation AS words, t.explained_at AS answered_at {_FROM}"
                     f" AND {OWNER_ANSWER} AND t.explained_at IS NOT NULL"}
    if await has_table("fin_explanations"):
        queries["edit"] = (f"SELECT {fields}, e.explanation AS words, e.explained_at AS answered_at"
                           f" FROM fin_explanations e JOIN fin_transactions t ON t.id = e.tx_id"
                           f" JOIN fin_accounts a ON a.id = t.account_id{_WHERE}"
                           " AND e.edited_by_owner AND e.status = 'explained' AND e.explained_by = 'owner'"
                           " AND e.explained_at IS NOT NULL")
    found: list[dict[str, Any]] = []
    async with get_session() as s:
        for via, sql in queries.items():
            stmt = text(sql).columns(amount=Numeric(38, 8), answered_at=DateTime()).bindparams(
                bindparam("refs", expanding=True), bindparam("kinds", expanding=True))
            found += [{**r, "via": via} for r in rows(await s.execute(
                stmt, {"refs": sorted(refs), "kinds": list(POSTINGS)}))]
    return sorted(found, key=lambda r: (r["answered_at"], r["id"], r["via"]))


async def _recorded() -> set[str]:
    async with get_session() as s:
        return set((await s.execute(text(
            "SELECT source_ref FROM fin_explain_rules WHERE source_ref IS NOT NULL"))).scalars())


async def _live(repo: Any) -> dict[tuple, str]:
    return {(r.pattern, r.account_id, r.direction, r.currency): " ".join(r.explanation.split())
            for r in await repo.rules() if r.exact}


async def learn(refs: set[str]) -> int:
    """Записать правила по новым ответам владельца. Возвращает число записанных правил."""
    repo = deps_plan.module("vera_shared.finance.explain_repo")
    rules_mod = deps_plan.module("vera_shared.finance.explain_rules")
    if (not refs or repo is None or rules_mod is None or not hasattr(repo, "learning_ready")
            or not await has_table("fin_explain_rules") or not await repo.learning_ready()):
        return 0
    found, recorded, live = await _answers(refs), await _recorded(), await _live(repo)
    written = tried = 0
    for answer in found:
        name, words = rules_mod.recipient(answer["counterparty_raw"]), " ".join((answer["words"] or "").split())
        amount = Decimal(str(answer["amount"]))
        if not name or len(name) > repo.PATTERN_MAX or not amount or not words:
            continue  # нет точного получателя или самого ответа — правила нет
        side, at = ("in" if amount > 0 else "out"), _naive(answer["answered_at"])
        ref = f"{answer['via']}:{answer['id']}@{at.isoformat()}"
        if ref in recorded or live.get((name, answer["account_id"], side, answer["currency"])) == words:
            continue
        if tried >= LIMIT:
            break
        tried += 1
        if await repo.add_rule(name, words, side, answer["currency"], account_id=answer["account_id"],
                               source_ref=ref, answered_at=at):
            written += 1
            live = await _live(repo)
    return written


async def learn_quietly(refs: set[str]) -> int:
    """Сбой записи правил не останавливает проход: ответы останутся и будут записаны следующим."""
    try:
        return await learn(refs)
    except Exception as exc:  # noqa: BLE001 — тип ошибки в журнал, без содержания
        log.warning("financier owner rules: %s", type(exc).__name__)
        return 0
