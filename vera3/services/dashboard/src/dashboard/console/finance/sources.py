"""Кандидаты из личных событий. В журнал запись попадает только по решению владельца."""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime, time
from decimal import Decimal
from email.utils import parseaddr
from types import MappingProxyType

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

from dashboard.console.finance import bidv, receipt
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
    for field in ("payer", "account_owner"):
        if item[field] != merged[field]:
            merged[field] = "unknown"
            merged["reason"] = "В источниках разные сведения об участниках. Сверьте владельца счёта и плательщика."
    merged["parts"] = [*merged.get("parts", []), *item.get("parts", [])]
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


def _proof(reference: str, kind: str, currency: str, amount: Decimal) -> str:
    if len(reference.strip()) < 4:
        return ""
    fields = [reference.strip(), kind, currency, str(amount.normalize())]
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


# Only explicit, line-local receipt labels are treated as components. A
# second real payment (even for the same amount) is not a receipt component.
PAID_TOTAL = re.compile(r"^\s*(?:amount paid|total paid|total charged|итого оплачено|всего оплачено)\s*[:=]?\s*$", re.I)
COMPONENT = re.compile(
    r"^\s*(?:subtotal|sub total|tax(?:es)?|vat|discount|service fee|delivery fee|booking fee|"
    r"подытог|налог|ндс|скидка|сервисный сбор|доставка)\s*[:=]?\s*$", re.I)
REPLY = re.compile(
    r"(?im)^(?:On [^\n]{1,500} wrote:|В [^\n]{1,500} написал[аи]?:)\s*$|^-{2,} ?Original Message ?-{2,}|"
    r"\bOn (?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,? [^\n]{5,200}? wrote:|"  # a flattened HTML letter keeps one line
    r"\b\d{4} ?г?\.?,? [^\n]{0,120}?(?:пишет|написал[аи]?):")


RELAYED = re.compile(r"\s*(?:fwd?|re|пересл|отв)\s*:", re.I)
ORIGIN = re.compile(r"(?im)^[ \t>*]*(?:from|от):[ \t*]*([^\n]*@[^\n]*)$")
PAYING = re.compile(CONFIRM.pattern + r"|\bоплат|\bзаплат|\bотдал|\bпотрат|\bперев[её]л|\bспис|\bpay(?:ment|ing)?\b", re.I)
CONDITION = re.compile(r"\b(?:if|when|unless|should|если|когда|в случае)\b", re.I)


def _quoted(body: str, matches: list[re.Match]) -> tuple[set[int], set[int]]:
    """Lines marked as a quote, and amounts after a reply header: there the author's own words may follow the old letter."""
    marked = {i for i, m in enumerate(matches)
              if body[body.rfind("\n", 0, m.start())+1:m.start()].lstrip().startswith(">")}
    boundary = REPLY.search(body)
    return marked, {i for i, m in enumerate(matches) if boundary and m.start() >= boundary.start()} - marked


def _issuer(row: dict, meta: dict, subject: str) -> tuple[str, str]:
    """The mailbox that numbered the payment, and the one a forwarded or answered letter only claims in its text."""
    if row["source"] != "gmail":
        return "", ""
    body, sender = row["content"] or "", str(meta.get("from") or "")
    if RELAYED.match(subject) or REPLY.search(body):
        inner = {parseaddr(m[1].strip())[1].casefold() for m in ORIGIN.finditer(body)}
        return "", inner.pop() if len(inner) == 1 else ""
    return parseaddr(sender)[1].casefold(), ""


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


def _place(found: receipt.Receipt, base: int, event_id: int, saved: Mapping[str, bool]) -> int | None:
    """Which copy of the total speaks for the payment: the one already in the ledger, else one nobody has rejected."""
    if found.index is None:
        return None
    order = [found.index, *sorted(found.same - {found.index})]
    keys = {i: f"evt-{event_id}-{base+i}" for i in order}
    # A rejected copy may leave a real payment waiting. A bill moved no money: one decision on its amount is enough.
    posted = [i for i in order if saved.get(keys[i])] or [i for i in order if not found.paid and keys[i] in saved]
    return next(iter(posted or [i for i in order if keys[i] not in saved]), found.index)


def _receipt_exclusions(body: str, matches: list[re.Match], excluded: set[int]) -> set[int]:
    labels = [body[body.rfind("\n", 0, m.start())+1:m.start()] for m in matches]
    active = [i for i in range(len(matches)) if i not in excluded]
    totals = [i for i in active if PAID_TOTAL.fullmatch(labels[i]) and parse_money(matches[i])]
    # Ambiguous or multi-payment documents keep all evidence for manual review.
    if len(totals) == 1 and all(i == totals[0] or COMPONENT.fullmatch(labels[i]) for i in active):
        return excluded | {i for i in active if i != totals[0]}
    return excluded


def extract(row: dict, chats: set[str], own: frozenset[str] = frozenset(), *,
            saved: Mapping[str, bool] = MappingProxyType({})) -> list[dict]:
    """`saved`: ids that have a decision in the ledger, True for a live posting."""
    if is_veranda_mail(row["source"], row["account"], row.get("meta")):
        return []
    if (row["source"], row["account"]) not in _scope():
        return []
    if row["project"] != "personal" or not policy.visible(row) or policy.work(row, chats):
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
    public, proven = _public_chat(row, meta), {}
    (seller, claim), bulk = _issuer(row, meta, subject), SKIP.search(combined)
    for body, attachment in _parts(row):
        unsafe = SENSITIVE.search(body) or OUTSIDE.search(body) or policy.STEP.search(body)
        matches = list(MONEY.finditer(body))
        letter = (bidv.read(body, subject, str(meta.get("from") or ""), matches)
                  if row["source"] == "gmail" and not attachment else None)
        pair = letter is None and _transfer_pair(body, subject, matches)
        quoted, later = _quoted(body, matches) if row["source"] == "gmail" and not attachment and not letter else (set(), set())
        slip = None if letter or public else _document(body, subject, matches, quoted, later)
        chosen = _place(slip, pos + 1, row["id"], saved) if slip else None
        excluded = set() if letter else quoted | (slip.parts | slip.same) - {chosen} if slip else _receipt_exclusions(body, matches, quoted)
        base = pos + 1
        # Preserve original match positions: saved proposals use evt-<event>-<position>.
        for index, match in enumerate(matches):
            pos += 1
            money = parse_money(match)
            if (unsafe or not money or (pair and index) or (letter and index in letter.skip)
                    or (index in excluded and f"evt-{row['id']}-{pos}" not in saved)):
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
            if BALANCE.search(before) and not told:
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
            document = slip if slip and index == chosen else None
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
            if ref:
                proven[(money, match.end() + ref.end())] = ref[1]
            else:
                ref = REFERENCE.search(before.split("\n")[-1])
                if ref and (money, match.start() - len(before.split("\n")[-1]) + ref.end()) in proven:
                    ref = None  # the number belongs to the equal amount before it
            reference = f"bank:bidv:{bank.reference}" if bank and bank.reference else "" if bank else ref[1] if ref else str(meta.get("transaction_id") or "").strip()
            twin, numbered = "", bool(document and document.number or ref)
            if document:
                # A file inside the letter may repeat the number of the payment without its date.
                reference = proven.setdefault((money, document.kind, document.number), document.identity(seller))
                twin = _proof(document.invoice or document.number, "twin", cur, amount)
            elif not bank and reference:
                twin = _proof(reference, "twin", cur, amount)
                # One id of the whole letter cannot stand for two equal amounts in its text.
                # A number is unique only inside its sender, however long it is.
                if not seller or not ref and (money, kind, base) in proven:
                    reference = ""
                else:
                    reference = f"payment:{seller}:{reference}" + f":{when.date()}" * (len(reference) < receipt.UNIQUE)
                proven[(money, kind, base)] = ""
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
            if doubt:
                status = "unverified"
            owner = "other" if FOREIGN.search(context) else _party(meta.get("account_owner"))
            payer = "other" if OTHER_PAYER.search(context) else _party(meta.get("payer"))
            account_key = bidv.fingerprint(row["account"], bank.account) if bank else ""
            if account_key in own:
                owner = payer = "self"
            key = f"evt-{row['id']}-{pos}"
            moment, fee, dated = when, None, True
            if document and document.when:
                dated = receipt.trusted(document.when, when)
                moment = document.when if dated else when
            old = index in later and not (document and document.when)
            if status == "receipt" and (old or not dated):
                status = "unverified"
            reason = [REASONS[status]]
            if old:
                reason.append("Сумма стоит после цитаты прежнего письма, оплата могла быть раньше")
            if doubt:
                reason.append("В письме есть слова об отказе. Сверьте, прошла ли оплата")
            if not dated:
                reason.append("Письмо говорит о давней оплате " + document.when.strftime("%d.%m.%Y") + ", показана дата письма")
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
            # A hold and the later settlement can share an ID. Never suppress the latter.
            # Ключ перевода не зависит от того, известен ли уже счёт: иначе проведённое письмо вернётся как новое.
            bucket = bank.kind if bank else kind
            proof = _proof(reference, status if status in ("declined", "hold") else bucket, cur, amount)
            merchant = _merchant(row)
            if bank:
                merchant["name"] = merchant["name"] or _shown(bank.party)[:80]
                dated = bidv.trusted(bank.when, when)
                moment = bank.when if dated else when
                fee = parse_money(matches[bank.fee]) if bank.fee is not None else None
                if not dated and status in ("receipt", "refund"):
                    status = "unverified"
                reason += _bank_notes(bank, dated, cur, fee)
            found.append({"id": key, "rev": 0, "source": src, "merchant": merchant, "day": moment.date().isoformat(),
                          "amount": str(amount), "currency": cur, "kind": kind, "title": f"{TITLES[kind]} · {src}",
                          "payer": payer, "account_owner": owner, "classification": status,
                          "monthly_hint": bool(MONTHLY.search(context)), "reason": ". ".join(reason),
                          "preview": ("Вложение" if attachment else "Событие") + " · " + moment.strftime("%d.%m.%Y %H:%M"),
                          "proof": proof, "evidence": [key], "needs_review": status not in SETTLED,
                          "parts": [f"evt-{row['id']}-{base+i}" for i in sorted(slip.parts | slip.same - {chosen})]
                          if document else [],
                          "twin": twin, "claim": claim if numbered and not bank else "",
                          "received_at": when.isoformat(), "fee": str(fee[1]) if fee else "",
                          "account_key": account_key,
                          "excerpt": _shown(nearby)[:180]})
    return found


async def collect(month: str, before: str = "") -> dict:
    return await BudgetAgent.review(month, before)


def _permitted():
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


def query():
    # Do not load other accounts, unclassified projects, or unrelated message bodies.
    text, financial, attachment = _signals()
    return select(E.id, E.source, E.account, E.project, E.occurred_at.label("at"),
                  E.metadata_.label("meta"), E.triage_metadata.label("triage"),
                  E.content_extra.label("extra"), E.content_text.label("content")).where(
        E.triage_status == "done", *_permitted(),
        or_(text & E.content_text.regexp_match(financial), text & E.metadata_["subject"].as_string().regexp_match(financial),
            attachment))


def received(left: datetime, right: datetime):
    """Период писем. Письма BIDV и чеки берутся с запасом: дату операции называет само письмо."""
    bank = (E.source == "gmail") & E.metadata_["from"].as_string().regexp_match(bidv.SENDER)
    slip = (E.source == "gmail") & E.metadata_["subject"].as_string().regexp_match(f"(?i){receipt.SUBJECT}")
    return or_((E.occurred_at >= left) & (E.occurred_at < right), slip & (E.occurred_at >= left - receipt.EARLY)
               & (E.occurred_at < right + receipt.LATE),
               bank & (E.occurred_at >= left - bidv.EARLY) & (E.occurred_at < right + bidv.LATE))


async def proposal(key: str) -> dict | None:
    if not _scope():
        return None
    ident = int(key.split("-")[1])
    async with get_session() as db:
        row = (await db.execute(query().where(E.id == ident))).mappings().first()
    if row:
        book = await st.rows(STORE)
        return next((r for r in await entries(dict(row), await repo.work_chats(), bidv.owned(book), saved=saved_ids(book))
                     if r["id"] == key), None)
    return None


def _plain(text: str) -> str:
    return " ".join(re.sub(r"(?m)^[ \t>]+", "", text).split()).casefold()


async def _original(row: dict, item: dict, claim: str, chats: set[str], own: frozenset[str]) -> str:
    """«From:» в пересланном тексте может написать кто угодно. Доказывает само первое письмо: его текст стоит здесь целиком."""
    text, proofs = _plain(row["content"] or ""), set()
    stmt = query().where(E.source == "gmail", E.id != row["id"], E.occurred_at <= row["at"],
                         func.lower(E.metadata_["from"].as_string()).contains(claim, autoescape=True))
    async with get_session() as db:
        events = (await db.execute(stmt.order_by(E.occurred_at.desc()).limit(200))).mappings().all()
    for event in events:
        meta = event["meta"] or {}
        if (_issuer(dict(event), meta, str(meta.get("subject") or ""))[0] == claim
                and (first := _plain(event["content"] or "")) and first in text):
            proofs |= {i["proof"] for i in extract(dict(event), chats, own) if i["proof"]
                       and (i["kind"], i["currency"], i["amount"]) == (item["kind"], item["currency"], item["amount"])}
    return proofs.pop() if len(proofs) == 1 else ""


async def entries(row: dict, chats: set[str], own: frozenset[str] = frozenset(), *,
                  saved: Mapping[str, bool] = MappingProxyType({})) -> list[dict]:
    """`extract`, где пересланное письмо сверено с первым письмом из той же почты."""
    items = extract(row, chats, own, saved=saved)
    for item in items:
        if (claim := item.pop("claim")) and not item["proof"]:
            item["proof"] = await _original(row, item, claim, chats, own)
    return items


async def posted_proofs(rows: list[dict]) -> set[str]:
    """Ключи решённых операций. Старый ключ не знал отправителя: он читается заново из письма самой проводки, журнал не меняется."""
    live = [r for r in rows if r.get("proof") and not r.get("reopened")]
    old = {r["id"] for r in live if r["id"].startswith("evt-") and not r["proof"].startswith(ISSUED)}
    proofs = {r["proof"] for r in live if r["id"] not in old}
    if old and _scope():
        async with get_session() as db:
            events = (await db.execute(query().where(E.id.in_({int(i.split("-")[1]) for i in old})))).mappings().all()
        chats, own, saved = await repo.work_chats(), bidv.owned(rows), saved_ids(rows)
        for event in events:
            proofs |= {i["proof"] for i in await entries(dict(event), chats, own, saved=saved) if i["id"] in old and i["proof"]}
    return proofs


def signature(item: dict) -> tuple:
    return item.get("settled") or item["day"], item["currency"], Decimal(item["amount"])


def moved(item: dict) -> bool:
    """Отказ и предложение денег не двигали: оплата на ту же сумму им не повтор."""
    return item["classification"] not in SETTLED


def saved_ids(rows: list[dict]) -> dict[str, bool]:
    return {r["id"]: not r["archived"] for r in rows if not r.get("reopened")}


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
        stmt = query().where(received(left, right))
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
        own = bidv.owned(rows)
        seen, saved = {r["id"]: r for r in rows}, saved_ids(rows)
        posted = await posted_proofs(rows)
        known = known_signatures(rows)
        state = await st.find("finance_review", "groups") or {}
        groups, twins = {}, set()
        for row in batch[:200]:
            records = [r for r in await entries(dict(row), chats, own, saved=saved) if start.isoformat() <= r["day"] < end.isoformat()]
            if not records:
                continue
            channel = coverage[_name(row["source"])]
            if not channel["latest"]:
                channel["latest"] = row["at"].replace(tzinfo=UTC).isoformat()
            for item in records:
                old = seen.get(item["id"])
                # Another payment of the same order or invoice is not hidden, only marked.
                again = bool(item["twin"]) and item["twin"] in twins
                if moved(item):
                    twins.add(item["twin"])
                if (old and not old.get("reopened")) or item["proof"] in posted:
                    continue
                item.pop("excerpt")
                item.pop("account_key")
                ident = item["proof"] or item["id"]
                if ident in groups:
                    merge_evidence(groups[ident], item)
                    continue
                item["rev"] = old["rev"] if old else 0
                item["possible_duplicate"] = moved(item) and (again or signature(item) in known)
                if moved(item):
                    known.add(signature(item))
                groups[ident] = item
        items = list(groups.values())
        for item in items:
            rule = rule_for(item, item, state)
            if rule and not item["possible_duplicate"]:
                item["rule"] = rule
                item["category"] = rule["category"]
            elif item["merchant"]["category"]:
                item["category"] = item["merchant"]["category"]
        return {"items": items, "next": str(batch[199]["id"]) if len(batch) > 200 else None,
                "channels": channels, "coverage": list(coverage.values())}
