"""Кандидаты из личных событий. В журнал запись попадает только по решению владельца."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections import Counter, defaultdict
from collections.abc import Mapping
from datetime import UTC, date, datetime, time
from decimal import Decimal
from email.utils import parseaddr

from fastapi import HTTPException
from sqlalchemy import String, cast, func, or_, select, tuple_
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as E
from vera_shared.media_policy import classify_chat_kind
from vera_shared.money.amounts import CODES, MASK, MONEY, parse_money
from vera_shared.money.finance_scope import finance_scope
from vera_shared.projects.source_identity import (
    VERANDA_MAIL_FIELDS,
    is_veranda_mail,
    veranda_mail_pattern,
)
from vera_shared.redact_view import redact_view

from dashboard.console.finance import bidv, letter_cache, receipt
from dashboard.console.finance.ledger import STORE, period
from dashboard.console.inbox import policy, repo
from dashboard.console.studio_team import state as st

SIGNALS = (
    ("refund", r"возврат средств|вернули деньги|возврат по|refund(?:ed)?|hoàn tiền"),
    ("transfer", r"между (?:своими )?счетами|на свой сч[её]т|between (?:my |own )?accounts|internal transfer"),
    ("receivable", r"мне долж(?:ен|на|ны)|должн(?:ик|ица)|owes me"),
    ("payable", r"я долж(?:ен|на)|мой долг|i owe"),
    ("bill", r"к оплате|оплатить до|сч[её]т на оплату|срок оплаты|payment due|due date|amount due|invoice due"),
    ("income", r"входящий перевод|received (?:a )?transfer|incoming transfer|credit amount|amount credited|зачисл|поступлен|получил[аи]? перевод|credited|payment received|tiền vào|ghi có|nhận tiền"),
    ("expense", r"списан|оплатил|оплачен|потратил|покупка|чек за|плат[её]ж|перев[её]л|перевод|"
                r"paid|receipt|charged|purchase|payment|debited|spent|transaction|thanh toán|ghi nợ|chuyển tiền|giao dịch|debit amount|outgoing transfer|tiền ra"),
    ("unknown", r"[+−-]\s*(?:[0-9]|" + CODES + r")"),
    ("bill", r"invoice|сч[её]т за|надо оплатить"),
    ("expense", r"удержан|холд|заблокирова|отклон[её]н|on hold|authorization|declined|tạm giữ|từ chối"),
)
PATTERNS = [(k, re.compile(p, re.I)) for k, p in SIGNALS]
SENSITIVE = re.compile(r"\b(?:otp|pin|cvv|cvc)\b|одноразов|код подтверждения|verification code|mã xác thực", re.I)
SKIP = re.compile(r"unsubscribe|отписаться|промокод|скидк[аи]|promo code", re.I)
TITLES = {"unknown": "Уточнить направление", "refund": "Возврат", "income": "Поступление", "expense": "Расход", "bill": "К оплате",
          "payable": "Я должен", "receivable": "Мне должны", "transfer": "Перевод"}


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
           "receipt": "Проверьте сумму, дату и участников операции",
           "offer": "Цена, предложение или условие. Деньги не двигались"}
#: О них владельцу решать нечего: отказ и предложение деньгами не были. Из истории они не удаляются.
SETTLED = ("declined", "offer")
OFFER = re.compile(
    r"\b(?:will|would|may|can) be (?:charged|debited)|\bif you (?:pay|order|book|switch|upgrade|choose|cancel)\b|"
    r"\b(?:starting|starts) (?:at|from)\b|\bsave up to\b|\bspecial (?:offer|price)\b|\bcould (?:get|receive|earn)\b|"
    r"буд[уе]т (?:списан|удержан)|если (?:вы )?(?:оплат|закаж|перейд|отмен)|предлага(?:ем|ю)|стоимость составит|с ценой|với giá", re.I)
OFFERED = re.compile(r"\s*(?:(?:will|would|may|can) be (?:charged|debited)|буд[уе]т (?:списан|удержан))", re.I)
CONFIRM = re.compile(r"списан|оплачен|оплатил|покупка|чек|зачисл|поступлен|paid|charged|receipt|payment received|debited|credited|ghi nợ|thanh toán", re.I)


def _scope() -> set[tuple[str, str]]:
    return finance_scope()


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
            "name": _shown(name)[:80],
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
    if not key or item["merchant"]["mixed"] or item["classification"] in ("declined", "hold", "unverified", "bill", "offer"):
        return None
    rule = state.get("rules", {}).get(state.get("links", {}).get(key, key))
    category = item["merchant"]["category"]
    return rule if rule and (not category or category == rule["category"]) else None


def merge_evidence(merged: dict, item: dict) -> None:
    merged["evidence"].append(item["id"])
    merged["others"] = [*merged.get("others", []), *foreign(item)]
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


ISSUED = "issuer:v1:"  # the key names who numbered the payment; older ledger rows have a key without it


def _proof(*fields: str) -> str:
    return ISSUED + hashlib.sha256(json.dumps(fields).encode()).hexdigest()


BALANCE = re.compile(
    r"(?:balance|остаток|баланс|số dư|so du|лимит|limit|доступно|available funds)"
    r"(?:\s+(?:after transaction|после операции|khả dụng|hiện tại))?\s*[:=]?\s*$", re.I)
CREDIT = re.compile(r"\bcredit(?:ed)?\s+amount\b|\bamount credited\b|ghi có|tiền vào|входящий перевод|incoming transfer", re.I)
DEBIT = re.compile(r"\bdebit(?:ed)?\s+amount\b|\bamount debited\b|ghi nợ|tiền ra|исходящий перевод|outgoing transfer", re.I)
SIGNED = re.compile(r"(?<![\w./:+-])([+−-])[ \t]*$")
GENERIC = re.compile(r"\btransaction\b|giao dịch|\bpayment\b|перевод|плат[её]ж", re.I)
OUT = re.compile(r"списан|покупка|оплатил|оплачен|потратил|перев[её]л|charged|debited|purchase|paid|spent|thanh toán|chuyển tiền", re.I)


def _direction(before: str, local: str, subject: str) -> str | None:
    # A sign belongs only to its own money token. Never infer it from a phone,
    # date, reference or an unrelated line of the bank notification.
    sign = SIGNED.search(before)
    label = before.rstrip().split("\n")[-1]
    incoming, outgoing = bool(CREDIT.search(label)), bool(DEBIT.search(label))
    for primary, context in ((True, local), (False, subject)):
        kinds = [k for k, rx in PATTERNS if k != "unknown" and rx.search(context)]
        if kinds and kinds[0] in ("transfer", "refund", "bill", "receivable", "payable"):
            return kinds[0]
        if primary and (sign or incoming or outgoing):
            if sign:
                incoming |= sign[1] == "+" or "income" in kinds
                outgoing |= sign[1] != "+" or bool(OUT.search(local))
            if incoming and outgoing:
                return "unknown"
            return "income" if incoming else "expense"
        if "income" in kinds:
            return "unknown" if OUT.search(context) else "income"
        if kinds and (not GENERIC.search(context) or OUT.search(context) or CONFIRM.search(context)
                      or HOLD.search(context) or DECLINE.search(context)):
            return kinds[0]
    return "unknown" if GENERIC.search(local + " " + subject) else None


def _transfer_pair(body: str, subject: str, matches: list[re.Match]) -> bool:
    """One two-sided bank receipt, not two independent ledger entries."""
    if len(matches) != 2 or not re.search(r"transfer|chuyển (?:tiền|khoản)|перевод", subject, re.I):
        return False
    first, second = matches
    if parse_money(first) != parse_money(second):
        return False
    left = body[:first.start()][-100:]
    right = body[first.end():second.start()][-100:]
    # SmartBanking receipts describe the debit account separately from the
    # transaction amount; the beneficiary's credit is not a second movement.
    bank_receipt = (re.fullmatch(r"(?:fwd:\s*)*interbank transfer receipt", subject.strip(), re.I)
                    and re.search(r"(?im)^\s*debit account\b", body[:first.start()])
                    and re.search(r"\btransaction amount\b[^\n]*$", left.rstrip(), re.I)
                    and CREDIT.search(right))
    return bool(bank_receipt or (DEBIT.search(left) and CREDIT.search(right))
                or (CREDIT.search(left) and DEBIT.search(right)))


def _shown(text: object) -> str:
    return MASK.sub("•••", redact_view(str(text or "")))


def _bank_notes(bank: bidv.Letter, dated: bool, currency: str, fee: tuple[str, Decimal] | None) -> list[str]:
    notes = []
    if not dated:
        notes.append("Дата операции в письме не читается, показана дата письма. Сверьте по выписке")
    if fee:
        notes.append(f"Комиссия банка отдельно: {fee[1]} {fee[0]}")
    if bank.kind != "unknown" and currency != "VND":
        notes.append("Это сумма покупки. Сколько списано со счёта в донгах, письмо не сообщает")
    return notes


REPLY = re.compile(
    r"(?im)^(?:On [^\n]{1,500} wrote:|В [^\n]{1,500} написал[аи]?:)\s*$|^-{2,} ?Original Message ?-{2,}|"
    r"\bOn (?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,? [^\n]{5,200}? wrote:|"  # a flattened HTML letter keeps one line
    r"\b\d{4} ?г?\.?,? [^\n]{0,120}?(?:пишет|написал[аи]?):")


CLOCK = re.compile(r"\b\d\d?:\d\d\b")
MAILBOX = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
RELAYED = re.compile(r"\s*(?:fwd?|re|пересл|отв)\s*:", re.I)
PAYING = re.compile(CONFIRM.pattern + r"|\bоплат|\bзаплат|\bотдал|\bпотрат|\bперев[её]л|\bспис|\bpay(?:ment|ing)?\b", re.I)
CONDITION = re.compile(r"\b(?:if|when|unless|should|если|когда|в случае)\b", re.I)


def _quoted(body: str, matches: list[re.Match]) -> tuple[set[int], set[int]]:
    """Lines marked as a quote, and amounts after a reply header: there the author's own words may follow the old letter."""
    marked = {i for i, m in enumerate(matches)
              if body[body.rfind("\n", 0, m.start())+1:m.start()].lstrip().startswith(">")}
    boundary = REPLY.search(body)
    return marked, {i for i, m in enumerate(matches) if boundary and m.start() >= boundary.start()} - marked


def _issuer(row: dict, meta: dict, subject: str) -> str:
    """The mailbox that numbered the payment. A forwarded or answered letter proves nothing about the first one."""
    if row["source"] != "gmail" or RELAYED.match(subject) or REPLY.search(row["content"] or ""):
        return ""
    return parseaddr(str(meta.get("from") or ""))[1].casefold()


def _document(body: str, subject: str, matches: list[re.Match], marked: set[int], after: set[int]) -> receipt.Receipt | None:
    """A forwarded receipt has no words of its own: then the old letter is the document."""
    whole = len(marked | after) == len(matches)
    return receipt.read(body, subject, matches, marked if whole else marked | after)


def _document_status(found: receipt.Receipt, near: str, body: str) -> str:
    if not found.paid:
        return "bill"
    if DECLINE.search(near) and not CONDITION.search(near):
        return "declined"
    if HOLD.search(near):
        return "hold"
    return "unverified" if DECLINE.search(body) else "receipt"


def _public_chat(row: dict, meta: dict) -> bool:
    """A broadcast channel, or a group the owner reads and never writes to. A family group is a supergroup too: it stays."""
    if row["source"] != "telegram" or meta.get("direction") != "received":
        return False
    kind = meta.get("chat_kind") or classify_chat_kind(str(meta.get("chat_type")), bool(meta.get("is_supergroup")))
    return kind == "channel" or kind == "group" and meta.get("owner_participates") is False


def extract(row: dict, chats: set[str], own: frozenset[str] = frozenset()) -> list[dict]:
    """Every amount of the letter, nothing is left out: `fold` decides what is a row and what lies inside one."""
    if is_veranda_mail(row["source"], row["account"], row.get("meta")):
        return []
    if (row["source"], row["account"]) not in _scope():
        return []
    if row["project"] != "personal" or not policy.visible(row) or policy.work_source(row, chats) or policy.names_work(row):
        return []
    meta = row["meta"] or {}
    subject = str(meta.get("subject") or "")
    combined = "\n".join([subject, row["content"] or "", str(meta.get("from", "")), str(meta.get("chat_title", ""))])
    if SENSITIVE.search(combined) or OUTSIDE.search(combined):
        return []
    src = _name(row["source"])
    when = row["at"].replace(tzinfo=UTC).astimezone(st.TZ)
    refused = row["source"] == "gmail" and bidv.refused(row["content"] or "", subject, str(meta.get("from") or ""))
    # The bank's own subject speaks of the whole operation, words elsewhere in its text may be a footer.
    final = refused and bidv.refused("", subject, str(meta.get("from") or ""))
    found = []
    pos = -1
    public, seller, bulk = _public_chat(row, meta), _issuer(row, meta, subject), SKIP.search(combined)
    letter_text = " ".join(" ".join([subject, *(body for body, _ in _parts(row))]).split()).casefold()
    receipts = {}
    for body, attachment in _parts(row):
        unsafe = SENSITIVE.search(body) or OUTSIDE.search(body) or policy.STEP.search(body)
        matches = list(MONEY.finditer(body))
        letter = (bidv.read(body, subject, str(meta.get("from") or ""), matches)
                  if row["source"] == "gmail" and not attachment else None)
        pair = letter is None and _transfer_pair(body, subject, matches)
        quoted, later = _quoted(body, matches) if row["source"] == "gmail" and not attachment and not letter else (set(), set())
        slip = None if letter or public else _document(body, subject, matches, quoted, later)
        base = group = pos + 1
        total = parse_money(matches[slip.index]) if slip and slip.index is not None else None
        if total:
            # The file may repeat the receipt of the letter, or hold its bill: one number, one sum, no two different days.
            first, day, paid = receipts.get((slip.number if slip.paid else slip.known, total), (base, None, True))
            group = first if (paid or not slip.paid) and (None in (day, slip.when) or day == slip.when) else base
            for number in {slip.number, slip.known} - {""}:
                receipts.setdefault((number, total), (group, slip.when, slip.paid))
        # Preserve original match positions: saved proposals use evt-<event>-<position>.
        for index, match in enumerate(matches):
            pos += 1
            money, cited = parse_money(match), index in quoted
            if unsafe or not money or (pair and index) or (letter and index in letter.skip):
                continue
            left = matches[index-1].end() if index else 0
            right = matches[index+1].start() if index+1 < len(matches) else len(body)
            before = body[max(left, match.start()-95):match.start()]
            after = body[match.end():min(right, match.end()+90)]
            if match["suffix"] and re.match(r"\w", body[match.end():match.end()+1]):
                continue
            line = before.rstrip().split("\n")[-1]
            # An explicit payment next to the amount outweighs every sign that takes a row away from the review.
            told = receipt.stated(line, after.split("\n")[0])
            if BALANCE.search(before) and not told or cited and not told:
                continue
            nearby = line + " " + match[0] + after.split("\n")[0]
            local = line + " " + (after.split("\n")[0] if index+1 == len(matches) else "")
            if not index and not any(rx.search(local) for k, rx in PATTERNS if k != "unknown"):
                local = before + " " + local
            kind = _direction(before, local, subject)
            bank = letter if letter and index == letter.index else None
            if bank:
                kind = "transfer" if bidv.between_own(bank, row["account"], own) else bank.kind
            elif pair:
                kind = "transfer" if any(rx.search(subject) for k, rx in PATTERNS if k == "transfer") else "unknown"
            document = slip if total and index == slip.index and group == base else None
            # «$12.00 Paid January 2, 2026» over a numbered receipt is its heading, not one more payment.
            heading = bool(total == money and slip.number and slip.when and receipt.STATED.match(after.lstrip()))
            inner = bool(slip and not document and not cited and (not told or heading or group != base and money == total))
            if document:
                kind = "expense" if document.paid else "bill"
            if not kind and index and re.fullmatch(r"\s*(?:и|and|,)\s*", before, re.I):
                kind = _direction("", body[:matches[0].start()][-95:], subject)
            if (bulk or SKIP.search(body)) and not (told or document and document.paid):
                continue
            if not kind and told:
                kind = "unknown"
            if not kind:
                continue
            context = local + " " + subject
            cur, amount = money
            tail = body[match.end():match.end()+90].split("\n")[0]
            following = MONEY.search(tail)
            ref = REFERENCE.search(tail[:following.start()] if following else tail)
            ref = ref or REFERENCE.search(before.split("\n")[-1])
            number = ref[1] if ref else "" if cited else str(meta.get("transaction_id") or "").strip() or (slip.number if slip else "")
            status = kind if kind in ("bill", "transfer", "refund") else "receipt" if CONFIRM.search(context) else "unverified"
            if kind == "unknown":
                status = "unverified"
            elif kind in ("income", "expense") and (CREDIT.search(line) or DEBIT.search(line)):
                status = "receipt"
            if not told and (status in ("receipt", "unverified") and (OFFER.search(line) or OFFERED.match(after))
                             or public and not (ref or PAYING.search(nearby))):
                status = "offer"
            if document:
                status = _document_status(document, line + match[0] + after, body)
            elif DECLINE.search(context):
                status = "declined"
            elif HOLD.search(context):
                status = "hold"
            if bank and kind != "unknown":
                status = "receipt" if kind == "expense" else kind
            if refused:
                status = "declined"
            doubt = document and status == "unverified" and DECLINE.search(body) or (told or bank) and status == "declined" and not final
            if doubt or cited:
                status = "unverified"
            owner = "other" if FOREIGN.search(context) else _party(meta.get("account_owner"))
            payer = "other" if OTHER_PAYER.search(context) else _party(meta.get("payer"))
            account_key = bidv.fingerprint(row["account"], bank.account) if bank else ""
            if account_key in own:
                owner = payer = "self"
            key = f"evt-{row['id']}-{pos}"
            moment, fee, dated = when, None, True
            named, header = (receipt.quoted_on(body, match.start()) if cited else
                             (slip.when if slip and (inner or money == total) else None, ""))
            if bank:
                dated = bidv.trusted(bank.when, when)
                moment = bank.when if dated else when
            elif named:
                dated = receipt.trusted(named, when)
                moment = named if dated else when
            old = index in later and not (document and document.when)
            if status == "receipt" and (old or not dated and not bank):
                status = "unverified"
            reason = [REASONS[status]]
            if old:
                reason.append("Сумма стоит после цитаты прежнего письма, оплата могла быть раньше")
            if doubt:
                reason.append("В письме есть слова об отказе. Сверьте, прошла ли оплата")
            if cited:
                reason.insert(0, "Из цитаты прежнего письма")
            if named and not dated:
                reason.append(f"Письмо говорит о давней оплате {named:%d.%m.%Y}, показана дата письма")
            elif cited and not named:
                reason.append("Даты в цитате нет, показана дата письма")
            if (bank or pair) and kind == "unknown" and status == "unverified":
                reason = ["Деньги ушли с вашего счёта. Укажите, расход это или перевод на другой свой счёт"
                          if account_key in own else
                          "В одном переводе указаны дебет и кредит. Сверьте, какой счёт ваш"]
            elif kind == "unknown":
                reason.append("Выберите направление по выписке")
            if owner == "other" or payer == "other":
                reason.append("Чужой счёт или другой плательщик, исключено из личного баланса")
            elif owner == "unknown" or payer == "unknown":
                reason.append("Уточните владельца счёта и плательщика")
            # Ключ перевода не зависит от того, известен ли уже счёт: иначе проведённое письмо вернётся как новое.
            day, proof = moment.date().isoformat(), ""
            if bank and bank.reference:
                proof = _proof("bidv", bank.reference, day, "declined" if status == "declined" else bank.kind, cur, str(amount.normalize()))
            elif number and seller and not bank and not cited:
                proof = _proof(seller, number, day, letter_text, str(pos))
            quote = receipt.quote(body, match.start()) if cited else ("", 0)
            text = quote[0] if cited else subject + "\n" + (body[:matches[min(quoted)].start()] if quoted else body)
            paid = receipt.paid_on(text) if cited else named
            numbers = {k: receipt.numbers(k, text) for k in receipt.NUMBERS}
            if ref:
                numbers["payment"] = {re.sub(r"[^a-z0-9]", "", ref[1].casefold())}
            number = re.sub(r"[^a-z0-9]", "", (ref[1] if ref else slip.known if slip and not cited else number).casefold())
            merchant = _merchant({**row, "meta": {}} if cited else row)
            if bank:
                merchant["name"] = merchant["name"] or _shown(bank.party)[:80]
                fee = parse_money(matches[bank.fee]) if bank.fee is not None else None
                if not dated and status in ("receipt", "refund"):
                    status = "unverified"
                reason += _bank_notes(bank, dated, cur, fee)
            found.append({"id": key, "rev": 0, "source": src, "merchant": merchant, "day": day,
                          "amount": str(amount), "currency": cur, "kind": kind, "title": f"{TITLES[kind]} · {src}",
                          "payer": payer, "account_owner": owner, "classification": status,
                          "monthly_hint": bool(MONTHLY.search(context)), "reason": ". ".join(reason),
                          "preview": ("Вложение" if attachment else "Из цитаты" if cited else "Событие") + " · " + moment.strftime("%d.%m.%Y %H:%M"),
                          "proof": proof, "evidence": [key], "needs_review": status not in SETTLED,
                          "twin": _proof("twin", number, cur, str(amount.normalize())) if number and not inner else "",
                          "group": f"{row['id']}-{group}", "lead": bool(document), "inner": inner, "cited": cited,
                          "numbers": numbers, "quote": quote, "header": header if named else "", "letter": letter_text,
                          "paid_on": paid.date().isoformat() if paid else "",
                          "issuer": address[0] if len(address := MAILBOX.findall(header)) == 1 else "" if cited else seller,
                          "received_at": when.isoformat(), "fee": str(fee[1]) if fee else "",
                          "account_key": account_key, "bank_code": bank.code if bank else "", "card": bank.card if bank else "",
                          "excerpt": _shown(nearby)[:180]})
    return found


async def collect(month: str, before: str = "") -> dict:
    return await BudgetAgent.review(month, before)


def permitted():
    headers = [E.metadata_[key].as_string() for key in VERANDA_MAIL_FIELDS]
    pattern = veranda_mail_pattern()
    excluded = or_(*(func.lower(func.coalesce(value, "")).regexp_match(pattern)
                     for value in headers))
    return (E.project == "personal", tuple_(E.source, E.account).in_(sorted(_scope())),
            or_(E.source != "gmail", ~excluded))


def _signals():
    # Use the same financial attachment predicate for selection and coverage.
    money = r"(?i)(?:[0-9]\s*(?:" + CODES + r")|(?:" + CODES + r")\s*[0-9])"
    text = E.content_text.regexp_match(money)
    attachment = cast(E.content_extra["attachments"], String)
    financial = r"(?i)(?:" + "|".join(pattern for _, pattern in SIGNALS) + ")"
    return text, financial, attachment.regexp_match(money) & attachment.regexp_match(financial)


def with_money():
    """Письма с суммой: без неё письмо ни в один список Финансов не попадает."""
    text, _, attachment = _signals()
    return text | func.coalesce(attachment, False)


def query():
    # Do not load other accounts, unclassified projects, or unrelated message bodies.
    text, financial, attachment = _signals()
    return select(E.id, E.source, E.account, E.project, E.occurred_at.label("at"),
                  E.metadata_.label("meta"), E.triage_metadata.label("triage"),
                  E.content_extra.label("extra"), E.content_text.label("content")).where(
        E.triage_status == "done", *permitted(),
        or_(text & E.content_text.regexp_match(financial), text & E.metadata_["subject"].as_string().regexp_match(financial),
            attachment))


def received(left: datetime, right: datetime):
    """Период писем. Кто называет день оплаты в тексте или вложении, берётся с запасом: месяц строки определяет этот день."""
    named = or_(*(text.regexp_match(receipt.DAYS) for text in (
        E.content_text, E.metadata_["subject"].as_string(), cast(E.content_extra["attachments"], String))),
                (E.source == "gmail") & E.metadata_["from"].as_string().regexp_match(bidv.SENDER))
    return or_((E.occurred_at >= left) & (E.occurred_at < right),
               named & (E.occurred_at >= left - receipt.EARLY) & (E.occurred_at < right + receipt.LATE))


async def proposal(key: str) -> dict | None:
    if not _scope():
        return None
    ident = int(key.split("-")[1])
    async with get_session() as db:
        row = (await db.execute(query().where(E.id == ident))).mappings().first()
    if row:
        own = bidv.owned(await st.rows(STORE))
        return next((r for r in extract(dict(row), await repo.work_chats(), own) if r["id"] == key), None)
    return None


def _money(item: dict) -> tuple[str, Decimal]:
    return item["currency"], Decimal(str(item["amount"]))


def _proven(item: dict, quote: dict) -> bool:
    """Цитата повторяет именно это письмо. Чего одна из сторон не называет, то не доказано, день доставки письма не считается."""
    pairs = {k: (item["numbers"][k], quote["numbers"][k]) for k in quote["numbers"]}
    return (_money(item) == _money(quote) and item["kind"] == quote["kind"] != "unknown"
            and item["issuer"] == quote["issuer"] != "" and item["paid_on"] == quote["paid_on"] != ""
            and any(len(a) == 1 and a == b for a, b in (pairs["receipt"], pairs["payment"]))
            and all(a & b for a, b in pairs.values() if a and b) and quote["quote"][0] in item["letter"])


def place_quotes(items: list[dict]) -> list[dict]:
    """Цитата лежит внутри подтверждённой строки той же оплаты (`_proven`) или внутри первой такой же цитаты, иначе она своя строка.

    Подходящая строка должна быть одна: из двух чеков с одним номером выбирать нельзя.
    Решения владельца на место не влияют. Счёт и неподтверждённая сумма цитату не забирают.
    """
    items = [{**i} for i in items]
    direct = [i for i in items if not i["cited"] and not i["inner"]]
    first, times = {}, Counter()
    for item in (i for i in items if i["cited"]):
        same = [i for i in direct if _proven(i, item)]
        home = same[0] if len(same) == 1 and same[0]["classification"] in ("receipt", "refund", "transfer") else None
        if not home and item["issuer"] and CLOCK.search(item["header"]):  # та же цитата — та же шапка с днём, временем и автором, тот же текст и место в нём
            key = (*_money(item), item["kind"], item["header"], *item["quote"])
            times[item["id"].rpartition("-")[0], key] += 1  # две одинаковые строки одного письма — две оплаты
            home = first.setdefault((key, times[item["id"].rpartition("-")[0], key]), item)
        home = home or item
        if not home["lead"]:
            home.update(group=home["id"], lead=True)
        if home is not item:
            item.update(group=home["group"], inner=True)
        item["repeat"] = any(i is not item and _money(i) == _money(item) for i in items)
    return items


async def _read_letters(rows: list[Mapping], chats: set[str], own: frozenset[str]) -> dict[int, list[dict]]:
    return await letter_cache.parsed(rows, lambda row: extract(row, chats, own), sorted(chats), sorted(own), sorted(_scope()))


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


def foreign(item: dict) -> list[dict]:
    """Цитаты из других писем внутри строки: у копии письма их может не быть."""
    return [i for i in item.get("others", []) if i["id"].split("-")[1] != item["id"].split("-")[1]]


def fold(items: list[dict], decided: Mapping[str, bool]) -> list[dict]:
    """Строки письма. Явная оплата — всегда своя строка, остальное лежит внутри главной суммы в `others`.

    `decided` — решения из журнала, True у проведённых. Если главную сумму отклонили или её нет, неявные суммы держит строка
    в «Отказах и предложениях», решения она не требует.
    """
    rows = []
    for group in dict.fromkeys(i["group"] for i in items):
        part = [i for i in items if i["group"] == group]
        main = next((i for i in part if i["lead"]), None)
        copies = [i for i in part if main and (i is main or i["inner"] and _money(i) == _money(main) and i["cited"] == main["cited"])]
        lead = next((i for i in copies if decided.get(i["id"])), None)
        # A bill moved no money: one refusal is enough for all copies of its sum.
        if main and not lead and main["id"] not in decided and not (main["kind"] == "bill" and any(i["id"] in decided for i in copies)):
            lead = main
        inner = [i for i in part if i is not lead and (i["inner"] or i is main) and i["id"] not in decided]
        rows += [i for i in part if i is not lead and i not in inner and decided.get(i["id"]) is not False]
        if not lead and inner:
            lead = {**inner.pop(0), "needs_review": False, "leftover": True, "classification": "offer", "proof": "", "twin": "",
                    "title": "Остальные суммы письма", "reason": "Главной оплаты в письме нет или она отклонена"}
        if lead:
            rows.append({**lead, "others": [_public(i) for i in inner]})
    return [{"others": [], **i} for i in rows]


def _public(item: dict) -> dict:
    return {k: v for k, v in item.items() if k not in ("group", "lead", "inner", "cited", "numbers", "quote", "header", "letter", "paid_on", "issuer", "account_key", "bank_code", "card", "excerpt")}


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


def signature(item: dict) -> tuple:
    return item.get("settled") or item["day"], item["currency"], Decimal(item["amount"])


def moved(item: dict) -> bool:
    """Отказ и предложение денег не двигали: оплата на ту же сумму им не повтор."""
    return item["classification"] not in SETTLED


def month_letters(start: date, end: date, book: list[dict]):
    """Письма месяца: по дате и по проводкам, которые владелец отнёс к этому месяцу."""
    left, right = (datetime.combine(d, time(), st.TZ).astimezone(UTC).replace(tzinfo=None) for d in (start, end))
    ids = {int(r["id"].split("-")[1]) for r in book if r["id"].startswith("evt-") and not r["archived"]
           and not r.get("reopened") and start.isoformat() <= r["day"] < end.isoformat()}
    return query().where(or_(received(left, right), E.id.in_(ids)))


def saved_ids(rows: list[dict]) -> dict[str, bool]:
    return {r["id"]: not r["archived"] for r in rows if not r.get("reopened")}


def known_signatures(rows: list[dict]) -> set[tuple]:
    known = {signature(r) for r in rows if not r["archived"] and not r.get("reopened")}
    known.update((paid, r["currency"], Decimal(r["amount"])) for r in rows if not r["archived"]
                 for paid in r.get("payments", {}).values())
    return known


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
        for row in page:
            for item in ready[row["id"]]:
                old = seen.get(item["id"])
                if not start.isoformat() <= (old["day"] if saved.get(item["id"]) else item["day"]) < end.isoformat():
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
                record = item["id"] if saved.get(item["id"]) else posted.get(item["proof"])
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
        return {"items": items, "attached": attached, "next": str(batch[size - 1]["id"]) if size and len(batch) > size else None,
                "channels": channels, "coverage": list(coverage.values())}
