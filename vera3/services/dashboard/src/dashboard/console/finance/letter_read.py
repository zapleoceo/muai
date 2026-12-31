"""Чтение писем из базы и разбор через кэш: одно предложение, письма страницы с перепиской, ключи проведённых операций."""
from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping
from decimal import Decimal

from sqlalchemy import String, cast, or_
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as E
from vera_shared.inbox import event_repo as repo

from dashboard.console.finance import (
    bidv,
    letter_cache,
    letter_extract,
    merchant_payment,
    receipt,
)
from dashboard.console.finance.ledger import STORE
from dashboard.console.finance.letter_decisions import saved_ids
from dashboard.console.finance.letter_fold import fold, place_quotes
from dashboard.console.finance.letter_query import _scope, query
from dashboard.console.finance.letter_words import ISSUED
from dashboard.console.studio_team import state as st


async def proposal(key: str) -> dict | None:
    if not _scope():
        return None
    ident = int(key.split("-")[1])
    async with get_session() as db:
        row = (await db.execute(query().where(E.id == ident))).mappings().first()
    if row:
        own = bidv.owned(await st.rows(STORE))
        return next((r for r in letter_extract.extract(dict(row), await repo.work_chats(), own) if r["id"] == key), None)
    return None


async def _read_letters(rows: list[Mapping], chats: set[str], own: frozenset[str]) -> dict[int, list[dict]]:
    return await letter_cache.parsed(rows, lambda row: letter_extract.extract(row, chats, own), sorted(chats), sorted(own), sorted(_scope()))


async def folded(rows: list[dict], chats: set[str], own: frozenset[str], book: list[dict], posted: Mapping[str, str]) -> dict[int, list[dict]]:
    """Строки каждого письма. Переписка с цитатами складывается целиком, строка принадлежит письму своей главной суммы."""
    decided = saved_ids(book)
    found = await _read_letters(rows, chats, own)
    result = {key: fold(place_quotes(items), decided) for key, items in found.items()}
    thread = E.metadata_["thread_id"].as_string()
    names = {str(r["meta"]["thread_id"]) for r in rows if r["source"] == "gmail" and (r["meta"] or {}).get("thread_id")}
    if not names:
        return result
    async with get_session() as db:
        letters = (await db.execute(query().where(E.source == "gmail", thread.in_(names)).order_by(E.occurred_at, E.id))).mappings().all()
    threads = defaultdict(list)
    for row in letters:
        threads[row["account"], str(row["meta"]["thread_id"])].append(row)
    parts = [part for part in threads.values() if any(re.search(receipt.QUOTED, row["content"] or "") for row in part)]
    found |= await _read_letters([row for part in parts for row in part if row["id"] not in found], chats, own)
    for part in parts:
        ids = [row["id"] for row in part]
        items = [i for row in part for i in found[row["id"]]]
        # A copy of a rejected letter is rejected too, the quotes inside it are not.
        gone = {i["id"]: False for i in items if i["id"] not in decided and decided.get(posted.get(i["proof"])) is False}
        result.update({key: [] for key in ids if key in result})
        for item in fold(place_quotes(items), {**decided, **gone}):
            if (key := int(item["id"].split("-")[1])) in result:
                result[key].append(item)
    return result


async def posted_proofs(rows: list[dict]) -> dict[str, str]:
    """Ключ решённой операции → её запись. Старый ключ не знал отправителя: он читается заново из письма, журнал не меняется."""
    live = [r for r in rows if r.get("proof") and not r.get("reopened")]
    old = {r["id"] for r in live if r["id"].startswith("evt-") and not r["proof"].startswith(ISSUED)}
    proofs = {r["proof"]: r["id"] for r in live if r["id"] not in old}
    if old and _scope():
        async with get_session() as db:
            events = (await db.execute(query().where(E.id.in_({int(i.split("-")[1]) for i in old})))).mappings().all()
        chats, own = await repo.work_chats(), bidv.owned(rows)
        found = await _read_letters(events, chats, own)
        proofs |= {i["proof"]: i["id"] for e in events for i in found[e["id"]] if i["id"] in old and i["proof"]}
    return proofs


async def merchant_fields(rows: list[dict]) -> dict[str, dict[str, str]]:
    """Recover proof for earlier journal rows from the same allowed source without rewriting them."""
    old = {r["id"]: r for r in rows if not r.get("archived") and not r.get("reopened") and not r.get("merchant_ref")
           and r.get("kind") in ("expense", "refund") and r["id"].startswith("evt-")}
    if not old or not _scope():
        return {}
    label = r"(?i)merchant[ \t]+reference"
    exact_source = or_(E.content_text.regexp_match(label), cast(E.content_extra["attachments"], String).regexp_match(label))
    stmt = query().where(E.id.in_({int(key.split("-")[1]) for key in old}), exact_source)
    async with get_session() as db:
        events = (await db.execute(stmt)).mappings().all()
    if not events:
        return {}
    found = await _read_letters(events, await repo.work_chats(), bidv.owned(rows))
    result = {}
    for items in found.values():
        for item in items:
            if not (saved := old.get(item["id"])) or not (data := merchant_payment.fields(item)):
                continue
            if (saved["kind"] == item["kind"] and saved["currency"] == item["currency"]
                    and Decimal(saved["amount"]) == Decimal(item["amount"])
                    and saved.get("card") in (None, "", item["card"])):
                result[item["id"]] = {**data, "card": item["card"]}
    return result
