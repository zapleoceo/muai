"""Официальные письма BIDV с номером операции попадают в журнал сами, без подтверждения.

Вид операции — по тем же правилам, что у Финансиста: перевод, если свои оба счёта или это снятие наличных; иначе деньги,
ушедшие со счёта, — расход. Категорию даёт правило владельца. Счёт ещё не назван своим — запись считается, а владельца
один раз спросят, его ли это счёт (`own_accounts.mark`). Отклонённое владельцем письмо второй раз не проводится.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from pydantic import ValidationError
from vera_shared.db.engine import get_session
from vera_shared.finance import explain_owner_rules, explain_view
from vera_shared.finance.explain_rules import TO_SELF, OwnerRule, Tx, owner_rule
from vera_shared.inbox import event_repo as repo

from dashboard.console.finance import (
    ledger,
    letter_decisions,
    letter_query,
    letter_read,
    letter_words,
    merchant_payment,
    own_accounts,
    same_purchase,
)
from dashboard.console.studio_team import state as st
from dashboard.loops import pause

log = logging.getLogger(__name__)
INTERVAL = 300
MOVED = ("receipt", "refund", "transfer")
Row = dict[str, Any]


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def since() -> datetime:
    """Одна граница на все запуски. Перезапуск и догрузка архива не открывают старые периоды."""
    async with st.atomic():
        if point := await st.find(*ledger.AUTOSTART):
            return datetime.fromisoformat(point["at"])
        started = _now()
        day = started.replace(tzinfo=UTC).astimezone(st.TZ).date().isoformat()
        await st.put(*ledger.AUTOSTART, {"at": started.isoformat(), "day": day})
        return started


def _bank(item: Row) -> bool:
    """Банк подтвердил движение: есть номер операции, счёт и читаемая дата."""
    return bool(item["proof"] and item["account_key"]) and item["classification"] in MOVED and item["day"] <= ledger.today().isoformat()


async def _letters(month: str, book: list[Row], started: datetime) -> list[Row]:
    """Операции из писем банка за месяц, о которых в журнале ещё нет решения."""
    start, end = ledger.period(month)
    stmt = letter_query.new_bank_letters(start, end, started)
    async with get_session() as db:
        letters = [dict(row) for row in (await db.execute(stmt)).mappings()]
    if not letters:
        return []
    allowed = [r["id"] for r in letters if not any(
        (r["meta"] or {}).get(k) == "other" for k in ("account_owner", "payer"))
        and not any(rx.search(r["content"] or "") for rx in (letter_words.FOREIGN, letter_words.OTHER_PAYER, letter_words.HOLD))]
    decided = await letter_read.posted_proofs(book)
    ready = await letter_read.folded(letters, await repo.work_chats(), own_accounts.read(book).own, book, decided)
    found: dict[str, Row] = {}
    first_day = started.replace(tzinfo=UTC).astimezone(st.TZ).date().isoformat()
    for item in (item for key in allowed for item in ready[key]):
        if (_bank(item) and item["proof"] not in decided and item["day"] >= first_day
                and item["day"].startswith(f"{start:%Y-%m}")):
            found.setdefault(item["proof"], item)
    return list(found.values())


def _said(item: Row, rules: list[OwnerRule]) -> str:
    """Ответ владельца об этом получателе, запомненный Финансистом."""
    if item["kind"] != "expense" or not item["merchant"]["name"]:
        return ""
    tx = Tx(0, 0, datetime.fromisoformat(item["received_at"]), -Decimal(item["amount"]), item["currency"],
            item["merchant"]["name"], op_type="card" if item["card"] else "statement")
    found = owner_rule(tx, rules)
    return found.explanation if found else ""


def record(item: Row, accounts: own_accounts.Accounts, rules: list[OwnerRule], state: Row) -> Row:
    """Запись журнала из письма банка."""
    said, kind = _said(item, rules), item["kind"]
    if said == TO_SELF:
        kind = "transfer"
    account = accounts.title(item["account_key"])
    owner = accounts.owner(item)
    title, target = item["merchant"]["name"] or item["title"], ""
    if kind == "transfer":
        known = item["target_key"] in accounts.own
        title = "Снятие наличных" if item["cash"] else "Перевод на свой счёт"
        target = own_accounts.CASH if item["cash"] else accounts.title(item["target_key"], item["target_end"], account) if known else own_accounts.ANOTHER
    body = ledger.Record(rev=0, kind=kind, day=item["day"], amount=item["amount"], currency=item["currency"], title=title[:160],
                         account=account, target=target, payer=owner, account_owner=owner,
                         category=said[:100] if kind == "expense" else "").clean()
    if kind == item["kind"] and not said and (rule := letter_decisions.rule_for(item, body, state)):
        body.update(category=rule["category"], purpose=rule["name"], applied_rule=rule["name"])
    return {**body, "source": item["source"], "proof": item["proof"], "classification": item["classification"], "by": "bank",
            "can_undo": False, **{k: item[k] for k in ("account_key", "target_key", "bank_code", "card") if item[k]},
            **merchant_payment.fields(item)}


def _learned(row: Row, accounts: own_accounts.Accounts) -> Row:
    """Что список счетов добавил к уже проведённому письму: владелец счёта и перевод вместо расхода."""
    fresh = dict(row)
    if not row.get("owner_answer"):
        owner = accounts.owner(row)
        fresh.update(payer=owner, account_owner=owner)
    key = row.get("target_key")
    if (row["kind"] == "expense" and fresh["account_owner"] == own_accounts.SELF
            and key in accounts.own and key != row["account_key"]):
        fresh.update(kind="transfer", title="Перевод на свой счёт", category="", target=accounts.title(key, other=row["account"]),
                     target_amount=row["amount"], target_currency=row["currency"])
    return fresh


async def _write(items: list[Row], observed: own_accounts.Accounts, started: datetime) -> int:
    """Журнал перечитывается под замком: решение владельца, записанное тем временем, остаётся в силе."""
    rules = await explain_owner_rules.rules() if items and explain_view.enabled() else []
    written = 0
    async with st.atomic():
        book = await st.rows(ledger.STORE)
        accounts, state = own_accounts.read(book), await st.find("finance_review", "groups") or {}
        if accounts != observed:
            return 0  # Владелец изменил список, следующий такт заново проверит допуск писем.
        saved = {row["id"]: row for row in book}
        decided = {row.get("proof") for row in book}
        attached = await same_purchase.for_evidence(book, items)
        for item in items:
            old = saved.get(item["id"])
            if item["proof"] in decided or old or item["id"] in attached:
                continue
            try:
                body = record(item, accounts, rules, state)
            except ValidationError as exc:
                log.warning("bank letter %s is left for review: %s", item["id"], exc.errors()[0]["type"])
                continue
            await st.edit(ledger.STORE, item["id"], 0, {**body, "auto_since": started.isoformat()})
            decided.add(item["proof"])
            written += 1
        for row in book:
            if (row.get("by") != "bank" or row.get("auto_since") != started.isoformat()
                    or row["archived"] or row.get("reopened")):
                continue
            if (fresh := _learned(row, accounts)) != row:
                await st.edit(ledger.STORE, row["id"], row["rev"], {k: v for k, v in fresh.items() if k != "id"})
    return written


async def tick() -> int:
    """Письма этого и прошлого месяца: банк присылает их и через несколько недель."""
    started = await since()
    if not letter_query.enabled():
        return 0
    book, first = await st.rows(ledger.STORE), ledger.today().replace(day=1)
    months = (first - timedelta(days=1), first)
    items = [item for day in months for item in await _letters(f"{day:%Y-%m}", book, started)]
    return await _write(items, own_accounts.read(book), started)


async def loop() -> None:
    while True:
        try:
            await tick()
        except Exception as exc:  # noqa: BLE001 — цикл не должен падать; текст ошибки может нести суммы
            log.warning("bank letters: %s", type(exc).__name__)
        await pause(INTERVAL)
