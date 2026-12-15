"""Кандидаты из личных событий. В журнал запись попадает только по решению владельца."""
from __future__ import annotations

import re
from datetime import UTC, datetime, time
from decimal import Decimal, InvalidOperation

from fastapi import HTTPException
from sqlalchemy import select, tuple_
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as E
from vera_shared.redact_view import redact_view

from dashboard.console.finance.ledger import STORE, period
from dashboard.console.inbox import policy, repo
from dashboard.console.studio_team import state as st

SOURCES = ("gmail", "telegram", "whatsapp", "instagram", "trello", "voice",
           "voice_command", "manual", "vera_memory")
SYMBOLS = {"₫": "VND", "đ": "VND", "₽": "RUB", "€": "EUR", "$": "USD", "₴": "UAH",
           "₸": "KZT", "฿": "THB", "руб": "RUB", "грн": "UAH", "rp": "IDR", "¥": "JPY"}
CODES = r"usd|eur|rub|vnd|idr|thb|uah|kzt|gbp|sgd|cny|jpy|aud|cad|hkd|aed|inr|pln|myr|₫|đ|₽|€|\$|₴|₸|฿|руб|грн|rp|¥"
NUM = r"(?:[0-9]{1,3}(?:[., \u00a0\u202f][0-9]{3})+|[0-9]{1,15})(?:[.,][0-9]{1,2})?"
MONEY = re.compile(
    rf"(?<!\w)(?P<prefix>{CODES})\s*(?P<value>{NUM})(?![0-9])|"
    rf"(?<![\w.,])(?P<amount>{NUM})\s*(?P<suffix>{CODES})(?![a-zа-я])", re.I)
SIGNALS = (
    ("transfer", r"между (?:своими )?счетами|на свой сч[её]т|between (?:my |own )?accounts|internal transfer"),
    ("receivable", r"мне долж(?:ен|на|ны)|должн(?:ик|ица)|owes me"),
    ("payable", r"я долж(?:ен|на)|мой долг|i owe"),
    ("bill", r"к оплате|оплатить до|сч[её]т на оплату|срок оплаты|payment due|due date|amount due|invoice due"),
    ("income", r"зачисл|поступлен|получил[аи]? перевод|возврат средств|credited|payment received|tiền vào|ghi có|nhận tiền|\+\s*[0-9]"),
    ("expense", r"списан|оплатил|оплачен|потратил|покупка|чек за|плат[её]ж|перев[её]л|перевод|"
                r"paid|receipt|charged|purchase|payment|debited|spent|transaction|thanh toán|ghi nợ|chuyển tiền|giao dịch|-\s*[0-9]"),
    ("bill", r"invoice|сч[её]т за|надо оплатить"),
)
PATTERNS = [(k, re.compile(p, re.I)) for k, p in SIGNALS]
SENSITIVE = re.compile(r"\b(?:otp|pin|cvv|cvc)\b|одноразов|код подтверждения|verification code|mã xác thực", re.I)
SKIP = re.compile(r"отклон[её]н|плат[её]ж не прош|declined|failed payment|payment failed|unsuccessful|"
                  r"unsubscribe|отписаться|промокод|скидк[аи]|promo code", re.I)
MASK = re.compile(r"(?<!\w)(?:\d[ -]?){9,19}(?!\d)|[^\s@]+@[^\s@]+|https?://\S+")
TITLES = {"income": "Поступление", "expense": "Расход", "bill": "К оплате",
          "payable": "Я должен", "receivable": "Мне должны", "transfer": "Перевод"}


def parse_money(match: re.Match) -> tuple[str, Decimal] | None:
    cur = (match["prefix"] or match["suffix"]).lower()
    value = "".join((match["value"] or match["amount"]).split())
    sep = max(value.rfind("."), value.rfind(","))
    tail = ""
    if sep >= 0 and len(value) - sep <= 3:
        value, tail = value[:sep], "." + value[sep + 1:]
    try:
        amount = Decimal(value.replace(".", "").replace(",", "") + tail)
    except InvalidOperation:
        return None
    if not 0 < amount < 10**15:
        return None
    return SYMBOLS.get(cur, cur.upper()), amount


def extract(row: dict, chats: set[str]) -> list[dict]:
    if row["project"] == "news" or policy.work(row, chats):
        return []
    text = row["content"] or ""
    if SENSITIVE.search(text) or SKIP.search(text):
        return []
    # Для уведомления банка достаточно строки операции. Не выдаём тело письма и контакты.
    body = text.partition("\n---\n")[2] or text
    subject = str((row["meta"] or {}).get("subject") or "")
    src = policy.NAMES[policy.channel(row["source"])]
    found = []
    for pos, match in enumerate(MONEY.finditer(body)):
        money = parse_money(match)
        if not money:
            continue
        before = body[max(0, match.start()-95):match.start()]
        if re.search(r"(?:balance|остаток|баланс|số dư|лимит|limit)\s*[:=]?\s*$", before, re.I):
            continue
        nearby = before + body[match.start():match.end()+60]
        kind = next((k for k, rx in PATTERNS if rx.search(nearby) or rx.search(subject)), None)
        if not kind:
            continue
        cur, amount = money
        # Отдельные источники повторяют сумму в теме и в квитанции.
        if any(x["currency"] == cur and Decimal(x["amount"]) == amount and x["kind"] == kind
               for x in found):
            continue
        label = MASK.sub("•••", redact_view(nearby))
        day = row["at"].replace(tzinfo=UTC).astimezone(st.TZ).date().isoformat()
        found.append({"id": f"evt-{row['id']}-{pos}", "rev": 0,
                      "source": src, "day": day, "amount": str(amount), "currency": cur,
                      "kind": kind, "title": f"{TITLES[kind]} · {src}",
                      "preview": " ".join(label.split())[:150]})
    return found


def query():
    return select(E.id, E.source, E.account, E.project, E.occurred_at.label("at"),
                  E.metadata_.label("meta"), E.triage_metadata.label("triage"),
                  E.content_text.label("content")).where(
        E.triage_status == "done", E.source.in_(SOURCES))


async def proposal(key: str) -> dict | None:
    ident = int(key.split("-")[1])
    async with get_session() as db:
        row = (await db.execute(query().where(E.id == ident))).mappings().first()
    if row:
        return next((r for r in extract(dict(row), await repo.work_chats()) if r["id"] == key), None)
    return None


async def collect(month: str, before: str = "") -> dict:
    start, end = period(month)
    left, right = [datetime.combine(d, time(), st.TZ).astimezone(UTC).replace(tzinfo=None)
                   for d in (start, end)]
    chats = await repo.work_chats()
    rows = await st.rows(STORE)
    seen = {r["id"] for r in rows}
    known = {(r["day"], r["currency"], Decimal(r["amount"])) for r in rows if not r["archived"]}
    # Сначала выбираем кандидатов по валюте в индексируемом окне месяца.
    stmt = query().where(E.occurred_at >= left, E.occurred_at < right,
                         E.content_text.regexp_match(r"(?i)(?:[0-9]\s*(?:" + CODES
                                                     + r")|(?:" + CODES + r")\s*[0-9])"))
    async with get_session() as db:
        if before:
            anchor = await db.scalar(select(E.occurred_at).where(E.id == int(before)))
            if anchor is None:
                raise HTTPException(409, "История изменилась. Обновите источники")
            stmt = stmt.where(tuple_(E.occurred_at, E.id) < (anchor, int(before)))
        result = await db.execute(stmt.order_by(E.occurred_at.desc(), E.id.desc()).limit(201))
        batch = result.mappings().all()
    items = []
    for row in batch[:200]:
        for r in extract(dict(row), chats):
            if r["id"] not in seen:
                sign = (r["day"], r["currency"], Decimal(r["amount"]))
                items.append({**r, "possible_duplicate": sign in known})
                known.add(sign)
    return {"items": items, "next": str(batch[199]["id"]) if len(batch) > 200 else None,
            "channels": sorted({policy.NAMES[policy.channel(k)] for k in SOURCES})}
