"""Кандидаты из личных событий для экрана. В журнал запись попадает только по решению владельца."""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime, time

from fastapi import HTTPException
from sqlalchemy import func, or_, select, tuple_
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as E
from vera_shared.inbox import event_repo as repo

from dashboard.console.finance import agent_pair_evidence, bidv, same_purchase
from dashboard.console.finance.ledger import STORE, period
from dashboard.console.finance.letter_decisions import (
    known_signatures,
    merge_evidence,
    moved,
    rule_for,
    saved_ids,
    signature,
)
from dashboard.console.finance.letter_fold import _money, _public, foreign
from dashboard.console.finance.letter_parts import _name
from dashboard.console.finance.letter_query import (
    _scope,
    month_letters,
    permitted,
    with_money,
)
from dashboard.console.finance.letter_read import folded, posted_proofs
from dashboard.console.studio_team import state as st


async def collect(month: str, before: str = "") -> dict:
    return await BudgetAgent.review(month, before)


PAGE = 200


class BudgetAgent:
    """Local, read-only Office agent. No model, scheduler, payment or ledger-write capabilities."""

    @staticmethod
    def profile() -> dict:
        return {"agent_def_id": "office-budget", "name": "Бюджет", "active": bool(_scope()),
                "model": "Локальная проверка", "local": True,
                "policy": {"department": "Личные финансы", "role": "Сверка чеков и платежей", "lead": None}}

    @staticmethod
    async def _gaps(left: datetime, right: datetime) -> list[tuple[str, str, int]]:
        """Письма о деньгах, которые не разобраны или без суммы. Их текст не читается."""
        incomplete = select(E.source, E.triage_status, func.count(E.id)).where(
            *permitted(), E.occurred_at >= left, E.occurred_at < right,
            or_(E.content_text.regexp_match(r"(?i)(?:чек|квитанци|плат[её]ж|оплат|оплач|списан|receipt|invoice|payment|charged)"),
                E.category.in_(("receipt", "finance", "payment"))),
            or_(E.triage_status != "done", ~with_money()),
        ).group_by(E.source, E.triage_status)
        async with get_session() as db:
            return [tuple(row) for row in await db.execute(incomplete)]

    @staticmethod
    async def _batch(stmt, before: str, size: int | None) -> list[Mapping]:
        async with get_session() as db:
            if before:
                anchor = await db.scalar(stmt.with_only_columns(E.occurred_at).where(E.id == int(before)))
                if anchor is None:
                    raise HTTPException(409, "История изменилась. Обновите источники")
                stmt = stmt.where(tuple_(E.occurred_at, E.id) < (anchor, int(before)))
            result = await db.execute(stmt.order_by(E.occurred_at.desc(), E.id.desc()).limit(size and size + 1))
            return list(result.mappings().all())

    @staticmethod
    async def review(month: str, before: str = "", size: int | None = PAGE, rows: list[dict] | None = None) -> dict:
        """Страница писем месяца, с `size=None` весь месяц сразу и без сводки о пропусках. `rows` — уже прочитанный журнал."""
        start, end = period(month)
        left, right = (datetime.combine(d, time(), st.TZ).astimezone(UTC).replace(tzinfo=None)
                       for d in (start, end))
        channels = sorted({_name(k) for k, _ in _scope()})
        coverage = {name: {"source": name, "latest": None, "gaps": 0, "unfinished": 0, "missing_amount": 0}
                    for name in channels}
        if not channels:
            return {"items": [], "next": None, "channels": [], "coverage": []}
        rows = await st.rows(STORE) if rows is None else rows
        batch, gaps, chats, posted = await asyncio.gather(
            BudgetAgent._batch(month_letters(start, end, rows), before, size),
            BudgetAgent._gaps(left, right) if size and not before else asyncio.sleep(0, []),
            repo.work_chats(), posted_proofs(rows))
        for key, status, count in gaps:
            channel = coverage[_name(key)]
            channel["gaps"] += count
            channel["missing_amount" if status == "done" else "unfinished"] += count
        own = bidv.owned(rows)
        seen, saved = {r["id"]: r for r in rows}, saved_ids(rows)
        known = known_signatures(rows)
        state = await st.find("finance_review", "groups") or {}
        groups, attached, twins = {}, {}, set()
        page = [dict(row) for row in batch[:size]]
        ready = await folded(page, chats, own, rows, posted)
        numbered = [item for group in ready.values() for item in group if item["kind"] in ("expense", "refund")]
        exact = await same_purchase.for_evidence(rows, numbered)
        details = set()
        if exact:
            for doc in await st.rows(same_purchase.STORE):
                proof = doc.get("agent_evidence", {})
                if (proof.get("components") and proof.get("relation") == "total"
                        and any(exact.get(peer) in doc["pair"] for peer in doc["pair"])
                        and await agent_pair_evidence.fields([doc], rows, numbered)):
                    details.update(proof["components"])
                    details.update(proof["repeated_totals"])
        for row in page:
            for item in ready[row["id"]]:
                if item["id"] in details and item["id"] not in seen:
                    continue
                matched = exact.get(item["id"])
                booked = matched or (item["id"] if saved.get(item["id"]) else None)
                if not start.isoformat() <= (seen[booked] if booked else item)["day"] < end.isoformat():
                    continue
                for one in (item, *item["others"]):
                    one["rev"] = seen[one["id"]]["rev"] if one["id"] in seen else 0
                for one in item["others"]:
                    one["possible_duplicate"] = _money(one) == _money(item) or signature(one) in known
                channel = coverage[_name(row["source"])]
                channel["latest"] = channel["latest"] or row["at"].replace(tzinfo=UTC).isoformat()
                # Another payment of the same order or invoice is not hidden, only marked.
                again = bool(item["twin"]) and item["twin"] in twins
                if moved(item):
                    twins.add(item["twin"])
                record = item["id"] if saved.get(item["id"]) else posted.get(item["proof"]) or matched
                if record:
                    inside = attached.setdefault(record, {"others": [], "evidence": [record]})
                    if record == item["id"]:
                        inside["others"] += item["others"]
                    else:
                        inside["evidence"].append(item["id"])
                        inside["others"] += foreign(item)
                    continue
                ident = item["proof"] or item["id"]
                if ident in groups:
                    merge_evidence(groups[ident], item)
                    continue
                item["possible_duplicate"] = moved(item) and (again or item.get("repeat", False) or signature(item) in known)
                if moved(item):
                    known.add(signature(item))
                groups[ident] = _public(item)
        items = list(groups.values())
        for item in items:
            rule = rule_for(item, item, state)
            if rule and not item["possible_duplicate"]:
                item["rule"] = rule
                item["category"] = rule["category"]
            elif item["merchant"]["category"]:
                item["category"] = item["merchant"]["category"]
        return {"items": items, "attached": attached, "merchant_evidence_refs": sorted(set(exact.values())),
                "next": str(batch[size - 1]["id"]) if size and len(batch) > size else None,
                "channels": channels, "coverage": list(coverage.values())}
