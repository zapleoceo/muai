"""Кандидаты из личных событий. В журнал запись попадает только по решению владельца."""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import UTC, datetime, time
from decimal import Decimal, InvalidOperation

from fastapi import HTTPException
from sqlalchemy import String, cast, func, or_, select, tuple_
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
    ("refund", r"возврат средств|вернули деньги|возврат по|refund(?:ed)?|hoàn tiền"),
    ("transfer", r"между (?:своими )?счетами|на свой сч[её]т|between (?:my |own )?accounts|internal transfer"),
    ("receivable", r"мне долж(?:ен|на|ны)|должн(?:ик|ица)|owes me"),
    ("payable", r"я долж(?:ен|на)|мой долг|i owe"),
    ("bill", r"к оплате|оплатить до|сч[её]т на оплату|срок оплаты|payment due|due date|amount due|invoice due"),
    ("income", r"зачисл|поступлен|получил[аи]? перевод|credited|payment received|tiền vào|ghi có|nhận tiền|\+\s*[0-9]"),
    ("expense", r"списан|оплатил|оплачен|потратил|покупка|чек за|плат[её]ж|перев[её]л|перевод|"
                r"paid|receipt|charged|purchase|payment|debited|spent|transaction|thanh toán|ghi nợ|chuyển tiền|giao dịch|-\s*[0-9]"),
    ("bill", r"invoice|сч[её]т за|надо оплатить"),
    ("expense", r"удержан|холд|заблокирова|отклон[её]н|on hold|authorization|declined|tạm giữ|từ chối"),
)
PATTERNS = [(k, re.compile(p, re.I)) for k, p in SIGNALS]
SENSITIVE = re.compile(r"\b(?:otp|pin|cvv|cvc)\b|одноразов|код подтверждения|verification code|mã xác thực", re.I)
SKIP = re.compile(r"unsubscribe|отписаться|промокод|скидк[аи]|promo code", re.I)
MASK = re.compile(r"(?<!\w)(?:\d[ -]?){9,19}(?!\d)|[^\s@]+@[^\s@]+|https?://\S+")
TITLES = {"refund": "Возврат", "income": "Поступление", "expense": "Расход", "bill": "К оплате",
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


DECLINE = re.compile(r"отклон[её]н|не (?:прош[её]л|выполнен|оплачен)|declined|failed payment|payment failed|unsuccessful|từ chối", re.I)
HOLD = re.compile(r"холд|удержан|заблокирова|резерв сумм|в обработке|on hold|authorization|pending|tạm giữ", re.I)
MONTHLY = re.compile(r"ежемесячн|каждый месяц|monthly|per month|hàng tháng", re.I)
REFERENCE = re.compile(r"(?:transaction|операци[яи]|транзакци[яи]|payment|плат[её]ж[а]?)\s*(?:id\b|№|#|номер|ref\b)\s*[:#-]?\s*([a-z0-9_-]{4,64})\b", re.I)
OUTSIDE = re.compile(r"(?<!\w)(?:veranda|веранда)(?!\w)", re.I)
FOREIGN = re.compile(r"чуж(?:ой|ого) сч[её]т|сч[её]т другого|third.party account|another person's account", re.I)
OTHER_PAYER = re.compile(r"оплатил[аи]? (?:другой|за меня)|paid by (?:someone else|another)", re.I)
REASONS = {"declined": "Операция отклонена", "hold": "Удержание, окончательное списание не подтверждено",
           "refund": "Возврат уменьшает расходы", "bill": "Счёт к оплате, подтверждения оплаты нет",
           "transfer": "Проверьте оба своих счёта", "unverified": "Упоминание суммы без подтверждения операции",
           "receipt": "Проверьте сумму, дату и участников операции"}
CONFIRM = re.compile(r"списан|оплачен|оплатил|покупка|чек|зачисл|поступлен|paid|charged|receipt|payment received|debited|credited|ghi nợ|thanh toán", re.I)


def _scope() -> set[tuple[str, str]]:
    """Only exact personal channel/account pairs from the protected deployment."""
    try:
        entries = json.loads(os.environ.get("VERA_FINANCE_SOURCES") or "[]")
    except ValueError:
        return set()
    if not isinstance(entries, list):
        return set()
    return {(entry[0], entry[1]) for entry in entries
            if isinstance(entry, list) and len(entry) == 2 and all(isinstance(v, str) for v in entry)
            and entry[0] in SOURCES and entry[1].strip() and "*" not in entry[1]}


def enabled() -> bool:
    return bool(_scope())


def _merchant(row: dict) -> dict:
    meta = row["meta"] or {}
    gateway = meta.get("is_aggregator") or meta.get("payment_gateway") or meta.get("is_gateway")
    gateway = gateway or str(meta.get("merchant_type", "")).casefold() in ("processor", "gateway", "aggregator")
    gateway = gateway or str(meta.get("merchant_name", "")).strip().casefold() in {
        "paypal", "stripe", "square", "payoneer", "momo", "google pay", "apple pay",
    }
    field = "submerchant_id" if gateway else "merchant_id"
    if not gateway and not meta.get(field):
        field = "counterparty_id"
        if not meta.get(field) and meta.get("counterparty_verified") is True:
            field = "counterparty_mask"
    ident = meta.get(field)
    name = meta.get("submerchant_name") if gateway else meta.get("merchant_name") or meta.get("counterparty_name")
    if not isinstance(ident, (str, int)) or str(ident).strip().casefold() in ("unknown", "n/a", "none", "null", "0"):
        ident = None
    processor = str(meta.get("merchant_id") or meta.get("payment_gateway") or "") if gateway else ""
    scope = [row["source"], row["account"], field, processor, str(ident).strip()]
    key = hashlib.sha256(json.dumps(scope).encode()).hexdigest() if ident and str(ident).strip() else ""
    return {"id": key, "scope": hashlib.sha256(json.dumps(scope[:2]).encode()).hexdigest(),
            "name": MASK.sub("•••", redact_view(str(name or "")))[:80],
            "category": redact_view(str(meta.get("receipt_category") or ""))[:80],
            "mixed": bool(meta.get("mixed_merchant") or meta.get("mixed_receipt"))}


def group_key(item: dict, record: dict) -> str:
    ident = record.get("verified_recipient") or item["merchant"]["id"]
    if not ident or record.get("payer") != "self" or record.get("account_owner") != "self":
        return ""
    return hashlib.sha256(json.dumps([ident, record["kind"], "self", "self"]).encode()).hexdigest()


def bind_recipient(item: dict, code: str) -> str:
    return hashlib.sha256(json.dumps([item["merchant"]["scope"], "verified", code.strip().casefold()]).encode()).hexdigest()


def rule_for(item: dict, record: dict, state: dict) -> dict | None:
    key = group_key(item, record)
    if not key or item["merchant"]["mixed"] or item["classification"] in ("declined", "hold", "unverified", "bill"):
        return None
    rule = state.get("rules", {}).get(state.get("links", {}).get(key, key))
    category = item["merchant"]["category"]
    return rule if rule and (not category or category == rule["category"]) else None


def merge_evidence(merged: dict, item: dict) -> None:
    merged["evidence"].append(item["id"])
    for field in ("payer", "account_owner"):
        if item[field] != merged[field]:
            merged[field] = "unknown"
            merged["reason"] = "В источниках разные сведения об участниках. Сверьте владельца счёта и плательщика."
    if merged["merchant"] != item["merchant"]:
        merged["merchant"]["mixed"] = True


def _name(source: str) -> str:
    return policy.NAMES[policy.channel(source)]


def _party(value: object) -> str:
    return value if value in ("self", "other") else "unknown"


def _parts(row: dict):
    body = row["content"] or ""
    yield body.partition("\n---\n")[2] or body, bool((row["meta"] or {}).get("media_kind"))
    # Only text that the existing pipeline already extracted. Never fetch bytes, URLs or external OCR.
    extra = row.get("extra")
    if not isinstance(extra, dict) or not isinstance(extra.get("attachments"), list):
        return
    for item in extra["attachments"]:
        if isinstance(item, dict):
            text = item.get("text") or item.get("ocr_text")
            if isinstance(text, str) and text.strip():
                yield text, True


def _proof(reference: str, kind: str, currency: str, amount: Decimal) -> str:
    if len(reference.strip()) < 4:
        return ""
    fields = [reference.strip(), kind, currency, str(amount.normalize())]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def extract(row: dict, chats: set[str]) -> list[dict]:
    if (row["source"], row["account"]) not in _scope():
        return []
    if row["project"] != "personal" or not policy.visible(row) or policy.work(row, chats):
        return []
    meta = row["meta"] or {}
    subject = str(meta.get("subject") or "")
    combined = "\n".join([subject, row["content"] or "", str(meta.get("from", "")), str(meta.get("chat_title", ""))])
    if SENSITIVE.search(combined) or SKIP.search(combined) or OUTSIDE.search(combined):
        return []
    src = _name(row["source"])
    when = row["at"].replace(tzinfo=UTC).astimezone(st.TZ)
    found = []
    pos = -1
    for body, attachment in _parts(row):
        unsafe = SENSITIVE.search(body) or SKIP.search(body) or OUTSIDE.search(body) or policy.STEP.search(body)
        for match in MONEY.finditer(body):
            pos += 1
            money = parse_money(match)
            if unsafe or not money:
                continue
            before = body[max(0, match.start()-95):match.start()]
            if re.search(r"(?:balance|остаток|баланс|số dư|лимит|limit)\s*[:=]?\s*$", before, re.I):
                continue
            nearby = before.split("\n")[-1] + body[match.start():match.end()+90].split("\n")[0]
            context = nearby + " " + subject
            if not any(rx.search(context) for _, rx in PATTERNS):
                context += " " + body[:100]
            kind = next((k for k, rx in PATTERNS if rx.search(context)), None)
            if not kind:
                continue
            cur, amount = money
            tail = body[match.end():match.end()+90].split("\n")[0]
            following = MONEY.search(tail)
            ref = REFERENCE.search(tail[:following.start()] if following else tail)
            if not ref:
                ref = REFERENCE.search(before.split("\n")[-1])
            reference = ref[1] if ref else str(meta.get("transaction_id") or "").strip()
            status = kind if kind in ("bill", "transfer", "refund") else "receipt" if CONFIRM.search(context) else "unverified"
            if DECLINE.search(context):
                status = "declined"
            elif HOLD.search(context):
                status = "hold"
            owner = "other" if FOREIGN.search(context) else _party(meta.get("account_owner"))
            payer = "other" if OTHER_PAYER.search(context) else _party(meta.get("payer"))
            key = f"evt-{row['id']}-{pos}"
            reason = [REASONS[status]]
            if owner == "other" or payer == "other":
                reason.append("Чужой счёт или другой плательщик, исключено из личного баланса")
            elif owner == "unknown" or payer == "unknown":
                reason.append("Уточните владельца счёта и плательщика")
            # A hold and the later settlement can share an ID. Never suppress the latter.
            proof = _proof(reference, status if status in ("declined", "hold") else kind, cur, amount)
            found.append({"id": key, "rev": 0, "source": src, "merchant": _merchant(row), "day": when.date().isoformat(),
                          "amount": str(amount), "currency": cur, "kind": kind, "title": f"{TITLES[kind]} · {src}",
                          "payer": payer, "account_owner": owner, "classification": status,
                          "monthly_hint": bool(MONTHLY.search(context)), "reason": ". ".join(reason),
                          "preview": ("Вложение" if attachment else "Событие") + " · " + when.strftime("%d.%m.%Y %H:%M"),
                          "proof": proof, "evidence": [key],
                          "excerpt": MASK.sub("•••", redact_view(nearby))[:180]})
    return found


async def collect(month: str, before: str = "") -> dict:
    return await BudgetAgent.review(month, before)


def _permitted():
    return (E.project == "personal", tuple_(E.source, E.account).in_(sorted(_scope())))


def _signals():
    # Use the same financial attachment predicate for selection and coverage.
    money = r"(?i)(?:[0-9]\s*(?:" + CODES + r")|(?:" + CODES + r")\s*[0-9])"
    text = E.content_text.regexp_match(money)
    attachment = cast(E.content_extra["attachments"], String)
    financial = r"(?i)(?:" + "|".join(pattern for _, pattern in SIGNALS) + ")"
    return text, financial, attachment.regexp_match(money) & attachment.regexp_match(financial)


def query():
    # Do not load other accounts, unclassified projects, or unrelated message bodies.
    text, financial, attachment = _signals()
    return select(E.id, E.source, E.account, E.project, E.occurred_at.label("at"),
                  E.metadata_.label("meta"), E.triage_metadata.label("triage"),
                  E.content_extra.label("extra"), E.content_text.label("content")).where(
        E.triage_status == "done", *_permitted(),
        or_(text & E.content_text.regexp_match(financial), text & E.metadata_["subject"].as_string().regexp_match(financial),
            attachment))


async def proposal(key: str) -> dict | None:
    if not _scope():
        return None
    ident = int(key.split("-")[1])
    async with get_session() as db:
        row = (await db.execute(query().where(E.id == ident))).mappings().first()
    if row:
        return next((r for r in extract(dict(row), await repo.work_chats()) if r["id"] == key), None)
    return None


def signature(item: dict) -> tuple:
    return item.get("settled") or item["day"], item["currency"], Decimal(item["amount"])


def known_signatures(rows: list[dict]) -> set[tuple]:
    known = {signature(r) for r in rows if not r["archived"] and not r.get("reopened")}
    known.update((paid, r["currency"], Decimal(r["amount"])) for r in rows if not r["archived"]
                 for paid in r.get("payments", {}).values())
    return known


class BudgetAgent:
    """Local, read-only Office agent. No model, scheduler, payment or ledger-write capabilities."""

    @staticmethod
    def profile() -> dict:
        return {"agent_def_id": "office-budget", "name": "Бюджет", "active": bool(_scope()),
                "model": "Локальная проверка", "local": True,
                "policy": {"department": "Личные финансы", "role": "Сверка чеков и платежей", "lead": None}}

    @staticmethod
    async def review(month: str, before: str = "") -> dict:
        start, end = period(month)
        left, right = (datetime.combine(d, time(), st.TZ).astimezone(UTC).replace(tzinfo=None)
                       for d in (start, end))
        channels = sorted({_name(k) for k, _ in _scope()})
        coverage = {name: {"source": name, "latest": None, "gaps": 0, "unfinished": 0, "missing_amount": 0}
                    for name in channels}
        if not channels:
            return {"items": [], "next": None, "channels": [], "coverage": []}
        stmt = query().where(E.occurred_at >= left, E.occurred_at < right)
        async with get_session() as db:
            if not before:
                # Count incomplete financial candidates without retrieving their content.
                text, _, attachment = _signals()
                missing = ~text & ~func.coalesce(attachment, False)
                incomplete = select(E.source, E.triage_status, func.count(E.id)).where(
                    *_permitted(), E.occurred_at >= left, E.occurred_at < right,
                    or_(E.content_text.regexp_match(r"(?i)(?:чек|квитанци|плат[её]ж|оплат|оплач|списан|receipt|invoice|payment|charged)"),
                        E.category.in_(("receipt", "finance", "payment"))),
                    or_(E.triage_status != "done", missing),
                ).group_by(E.source, E.triage_status)
                for key, status, count in await db.execute(incomplete):
                    channel = coverage[_name(key)]
                    channel["gaps"] += count
                    channel["missing_amount" if status == "done" else "unfinished"] += count
            if before:
                anchor = await db.scalar(stmt.with_only_columns(E.occurred_at).where(E.id == int(before)))
                if anchor is None:
                    raise HTTPException(409, "История изменилась. Обновите источники")
                stmt = stmt.where(tuple_(E.occurred_at, E.id) < (anchor, int(before)))
            result = await db.execute(stmt.order_by(E.occurred_at.desc(), E.id.desc()).limit(201))
            batch = result.mappings().all()
        chats = await repo.work_chats()
        rows = await st.rows(STORE)
        seen = {r["id"]: r for r in rows}
        posted = {r["proof"] for r in rows if r.get("proof") and not r.get("reopened")}
        known = known_signatures(rows)
        state = await st.find("finance_review", "groups") or {}
        groups = {}
        for row in batch[:200]:
            records = extract(dict(row), chats)
            if not records:
                continue
            channel = coverage[_name(row["source"])]
            if not channel["latest"]:
                channel["latest"] = row["at"].replace(tzinfo=UTC).isoformat()
            for item in records:
                old = seen.get(item["id"])
                if (old and not old.get("reopened")) or item["proof"] in posted:
                    continue
                item.pop("excerpt")
                ident = item["proof"] or item["id"]
                if ident in groups:
                    merge_evidence(groups[ident], item)
                    continue
                item["rev"] = old["rev"] if old else 0
                item["possible_duplicate"] = signature(item) in known
                known.add(signature(item))
                groups[ident] = item
        for item in groups.values():
            rule = rule_for(item, item, state)
            if rule and not item["possible_duplicate"]:
                item["rule"] = rule
                item["category"] = rule["category"]
            elif item["merchant"]["category"]:
                item["category"] = item["merchant"]["category"]
        return {"items": list(groups.values()), "next": str(batch[199]["id"]) if len(batch) > 200 else None,
                "channels": channels, "coverage": list(coverage.values())}
