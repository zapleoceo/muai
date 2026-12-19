"""Сообщение об оплате и карточки, к которым оно может относиться. Решает агент-диспетчер."""
from __future__ import annotations

import re

from vera_shared.ingest.envelope import message_body
from vera_shared.telegram_peer import marked_chat_id

from dashboard.console.inbox import context, markers, repo
from dashboard.console.inbox.policy import Row, visible, work

_PAID = re.compile(r"\b(?:оплачено|оплачен[аы]?|оплатил[аи]?|перев[её]л[аи]?|"
                   r"оплата (?:прошла|получена|поступила)|плат[её]ж (?:прош[её]л|получен)|"
                   r"paid|payment received|payment successful)\b", re.I)


def _body(row: Row) -> str:
    return message_body(row.get("content") or "").casefold()


def payment_notice(row: Row) -> bool:
    return row["source"] == "telegram" and bool(_PAID.search(_body(row)))


async def candidates(row: Row, chats: set[str]) -> set[str]:
    meta = row["meta"] or {}
    peer = marked_chat_id(meta)
    if peer is None or meta.get("external_reply") or (peer < 0 and not meta.get("sender_id")):
        return set()
    # Сравниваем только сообщения одного аккаунта, конкретного диалога и автора.
    earlier = [r for r in await repo.neighbours([row], days=90)
               if r["at"] < row["at"] and context.thread(r) == context.thread(row)
               and (peer > 0 or (r["meta"] or {}).get("sender_id") == meta["sender_id"])
               and visible(r) and not work(r, chats) and not payment_notice(r)]
    bindings = await repo.obligation_refs([r["id"] for r in earlier])
    refs = markers.invoice_refs(_body(row))
    reply = meta.get("reply_to_msg_id")
    matches = {}
    for prior in earlier:
        if reply and (prior["meta"] or {}).get("msg_id") != reply:
            continue
        if refs and markers.invoice_refs(_body(prior)) != refs:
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
    return set(matches) & set(active)
