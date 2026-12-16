"""Сверка сообщения с открытым обязательством. Никогда не проводит и не подтверждает платёж."""
from __future__ import annotations

import hashlib
import re
from decimal import Decimal

from vera_shared.ingest.envelope import message_body
from vera_shared.office.intake_common import office_room
from vera_shared.room.messages import post_message
from vera_shared.telegram_peer import marked_chat_id

from dashboard.console.inbox import context, repo
from dashboard.console.inbox.policy import Row, visible, work

_PAID = re.compile(r"\b(?:оплачено|оплачен[аы]?|оплатил[аи]?|перев[её]л[аи]?|"
                   r"оплата (?:прошла|получена|поступила)|плат[её]ж (?:прош[её]л|получен)|"
                   r"paid|payment received|payment successful)\b", re.I)
_NEGATIVE = re.compile(r"\b(?:не|нет|отмен\w*|ошиб\w*|верну\w*|not|unpaid|failed|cancelled)\b|\?", re.I)
_INVOICE = re.compile(r"(?:сч[её]т[ау]?|заказ[ау]?|invoice|order)\s*(?:№|#|n[o.]?)?\s*"
                      r"([a-zа-я0-9-]*\d[a-zа-я0-9-]*)\b", re.I)
_AMOUNT = re.compile(r"(?<![\d,.])(\d+(?:[ \u00a0]\d{3})*(?:[,.]\d{1,2})?)\s*"
                     r"(₽|руб(?:ля|лей)?|rub|usd|\$|vnd|₫|eur|€|грн|uah|₴)(?!\w)", re.I)
_UNITS = {"₽": "rub", "руб": "rub", "рубля": "rub", "рублей": "rub", "$": "usd",
          "₫": "vnd", "€": "eur", "грн": "uah", "₴": "uah"}


def _body(row: Row) -> str:
    return message_body(row.get("content") or "").casefold()


def payment_notice(row: Row) -> bool:
    return row["source"] == "telegram" and bool(_PAID.search(_body(row)))


def _amount(body: str) -> tuple[Decimal, str] | None:
    pairs = _AMOUNT.findall(body)
    if len(pairs) != 1:
        return None
    number, unit = pairs[0]
    return Decimal("".join(number.split()).replace(",", ".")), _UNITS.get(unit, unit)


async def _matching(row: Row, chats: set[str]) -> dict[str, Row]:
    meta = row["meta"] or {}
    peer = marked_chat_id(meta)
    if peer is None or meta.get("external_reply") or (peer < 0 and not meta.get("sender_id")):
        return {}
    # Сравниваем только сообщения одного аккаунта, конкретного диалога и автора.
    earlier = [r for r in await repo.neighbours([row], days=90)
               if r["at"] < row["at"] and context.thread(r) == context.thread(row)
               and (peer > 0 or (r["meta"] or {}).get("sender_id") == meta["sender_id"])
               and visible(r) and not work(r, chats) and not payment_notice(r)]
    bindings = await repo.obligation_refs([r["id"] for r in earlier])
    refs = _INVOICE.findall(_body(row))
    reply = meta.get("reply_to_msg_id")
    matches = {}
    for prior in earlier:
        if reply and (prior["meta"] or {}).get("msg_id") != reply:
            continue
        if refs and _INVOICE.findall(_body(prior)) != refs:
            continue
        receipt = prior["receipt"] or {}
        keys = bindings.get(prior["id"], set())
        if receipt.get("task_id"):
            keys.add(receipt["task_id"])
        if receipt.get("role") == "finance" or re.search(
                r"сч[её]т|оплат|долг|плат[её]ж|invoice|payment", _body(prior)):
            for key in keys:
                matches.setdefault(key, prior)
    active = await repo.outstanding(set(matches))
    return {k: v for k, v in matches.items() if k in active}


async def reconcile_payment(row: Row, chats: set[str]) -> Row:
    candidates = await _matching(row, chats)
    body = _body(row)
    refs = _INVOICE.findall(body)
    if len(candidates) != 1:
        return {"decision": "action", "reason": "Сверка оплаты · обязательство не определено однозначно. "
                "Проверьте вручную, автоматической привязки нет", "review": True}
    key, prior = next(iter(candidates.items()))
    expected, amount = _amount(_body(prior)), _amount(body)
    certain = bool(expected and amount and expected == amount and amount[0] > 0
                   and not _NEGATIVE.search(body) and len(refs) <= 1)
    if certain:
        reason = "Сообщение об оплате · сумма и валюта совпали. Окончательное подтверждение вручную"
    else:
        reason = "Сверка оплаты · сумма, валюта или статус требуют проверки"
    digest = hashlib.sha256(f"{key}:{prior['id']}:{certain}".encode()).hexdigest()[:32]
    await post_message(room=office_room(), message_id="inbox-payment-" + digest,
                       from_agent="office_dashboard", task_id=key, status="info" if certain else "request",
                       body=reason + ". Сверьте источник во Входящих. Платёж и закрытие не выполнялись.")
    return {"decision": "action", "task_id": key, "reason": reason,
            "role": "finance", "review": not certain}
