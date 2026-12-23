"""Read dispatcher handoffs, never raw messages. Keep one current decision per event in Studio (084)."""
from __future__ import annotations

from typing import Any

from sqlalchemy import String, bindparam, cast, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models_console import ConsoleStudioItemRow as Doc
from vera_shared.db.models_inbox import InboxItemRow as Item
from vera_shared.db.models_money import EventMoneyRow as Money
from vera_shared.inbox.clarification import KIND as QUESTION
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.projects.source_identity import is_sepay_sender, is_veranda_mail

from dashboard.console.financier import flag
from dashboard.console.financier.suggestions import fingerprint

KIND = "finance_event_result"
LABELS = {"include": "Учесть", "exclude": "Исключить", "clarify": "Уточнить"}


async def handoffs(db: AsyncSession, *, ids: list[int], lock: bool = False) -> list[dict[str, Any]]:
    query = select(Item, Event.id, Event.project, Event.source, Event.account, Event.metadata_).join(
        Event, Item.source_ref == cast(Event.id, String)).where(
        Item.source_kind == "event", Item.reaction == "to_finance", Item.status == "decided",
        Item.task_id.is_(None), Event.triage_status.is_distinct_from("hidden"))
    query = query.where(Event.id.in_(ids))
    if lock:
        await db.execute(select(Event.id).where(Event.id.in_(ids)).with_for_update())
        query = query.with_for_update(of=Item)
    rows = await db.execute(query.order_by(Item.id.desc()))
    batch = []
    for item, ident, project, source, account, meta in rows:
        receipt = item.kv_receipt or {}
        if (is_sepay_sender(source, meta) or is_veranda_mail(source, account, meta)
                or is_veranda_mail(item.source, item.account, meta)
                or receipt.get("project_rule") in ("veranda_mail", "veranda_sepay")):
            continue
        batch.append({"event_id": ident, "item_id": item.id, "source": source,
                      "project": inbox_project_key(receipt.get("project") or project),
                      "tx_id": item.tx_id})
    if not batch:
        return []
    keys = [row["event_id"] for row in batch]
    links = await db.execute(text(
        "SELECT event_id, min(tx_id) FROM fin_tx_links WHERE kind='receipt' AND event_id IN :ids"
        " GROUP BY event_id HAVING count(*)=1").bindparams(bindparam("ids", expanding=True)), {"ids": keys})
    linked = dict(links.all())
    answers = dict((await db.execute(select(Doc.id, Doc.body["answered_at"].as_string()).where(
        Doc.kind == QUESTION, Doc.id.in_([str(k) for k in keys])))).all())
    facts: dict[int, list[dict]] = {}
    for money in (await db.execute(select(Money.event_id, Money.amount, Money.currency, Money.origin,
                                          Money.occurred_at, Money.excerpt).where(Money.event_id.in_(keys))
                                   .order_by(Money.id))).mappings():
        facts.setdefault(money["event_id"], []).append(dict(money))
    for row in batch:
        row["tx_id"] = row["tx_id"] or linked.get(row["event_id"])
        money = facts.get(row["event_id"], [])
        row["money"] = [{k: v for k, v in fact.items() if k != "excerpt"} for fact in money]
        row["revision"] = fingerprint(row, answers.get(str(row["event_id"])))  # a receipt text reopens no decision
        row["money"] = money
    return batch


async def decisions(db: AsyncSession, items: list[dict]) -> dict[int, dict]:
    keys = [str(item["event_id"]) for item in items]
    if not keys:
        return {}
    return {int(key): body for key, body in await db.execute(
        select(Doc.id, Doc.body).where(Doc.kind == KIND, Doc.id.in_(keys)))}


async def progress() -> dict[str, int]:
    """Финансовые события всех дат: сколько всего, решено, ждёт владельца и осталось."""
    count = {"total": 0, "done": 0, "waiting_owner": 0, "left": 0}
    before = None
    while True:
        async with get_session() as db:
            query = select(Item.id, Item.source_ref).where(
                Item.source_kind == "event", Item.reaction == "to_finance", Item.status == "decided",
                Item.task_id.is_(None))
            if before is not None:
                query = query.where(Item.id < before)
            page = (await db.execute(query.order_by(Item.id.desc()).limit(500))).all()
            if not page:
                return count
            before = page[-1].id
            ids = [int(ref) for _, ref in page if ref.isdecimal() and int(ref) < 2**63]
            items = await handoffs(db, ids=ids) if ids else []
            docs = await decisions(db, items)
        for item in items:
            body = docs.get(item["event_id"], {})
            decided = body.get("decision") if body.get("revision") == item["revision"] else None
            count["total"] += 1
            count["left" if not decided else "waiting_owner" if decided == "clarify" else "done"] += 1


async def event_results(ids: list[int]) -> dict[int, str]:
    if not ids or not flag.enabled():
        return {}
    async with get_session() as db:
        items = await handoffs(db, ids=ids)
        docs = await decisions(db, items)
    results = {}
    for item in items:
        body = docs.get(item["event_id"], {})
        label = LABELS.get(body.get("decision"))
        if label and body.get("revision") == item["revision"]:
            results[item["event_id"]] = f"Финансист · {label} · {body['reason']}"
    return results
