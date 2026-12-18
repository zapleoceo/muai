"""Чеки, платежи, доставки и служебные подтверждения: сверка с открытой карточкой.

Идёт раньше фильтра массовых рассылок: заголовок List-Unsubscribe или ярлык Gmail сам по себе
не отменяет письмо о платеже или доставке. Привязка только по проверяемому контексту:
та же переписка, номер заказа или счёта, сумма и валюта. Задача автоматически не создаётся:
нет совпадения — запись остаётся фактом в памяти.
"""
from __future__ import annotations

import hashlib

from vera_shared.office.intake_common import office_room
from vera_shared.room.messages import post_message

from dashboard.console.inbox import context, markers, payments, repo
from dashboard.console.inbox.policy import Row, visible, work

TIERS = {3: "номер заказа или счёта", 2: "сумма и валюта", 1: "та же переписка"}


async def match_card(row: Row, chats: set[str]) -> tuple[str, str] | None:
    """Единственная открытая карточка из той же переписки с наивысшим основанием, иначе None."""
    key, mine, amount = context.thread(row), markers.references(row), markers.paid_amount(markers.text_of(row))
    earlier = [r for r in await repo.neighbours([row], days=90)
               if r["at"] < row["at"] and context.thread(r) == key and visible(r) and not work(r, chats)]
    bindings = await repo.obligation_refs([r["id"] for r in earlier])
    best: dict[str, int] = {}
    for prior in earlier:
        cards = set(bindings.get(prior["id"], set()))
        if (prior["receipt"] or {}).get("task_id"):
            cards.add(prior["receipt"]["task_id"])
        theirs = markers.references(prior)
        if mine & theirs:
            tier = 3
        elif mine and theirs:
            continue  # другое дело в той же переписке: не склеиваем
        elif amount and amount == markers.paid_amount(markers.text_of(prior)):
            tier = 2
        else:
            tier = 1
        for card in cards:
            best[card] = max(best.get(card, 0), tier)
    active = await repo.outstanding(set(best))
    ranked = {card: tier for card, tier in best.items() if card in active}
    if not ranked:
        return None
    top = max(ranked.values())
    winners = [card for card, tier in ranked.items() if tier == top]
    return (winners[0], TIERS[top]) if len(winners) == 1 else None


async def settle(row: Row, chats: set[str]) -> Row:
    """Сначала прежний строгий маршрут оплаты; общая сверка только запасной вариант. Закрытий нет."""
    if not payments.payment_notice(row):
        return await reconcile(row, chats)
    strict = await payments.reconcile_payment(row, chats)
    if strict.get("task_id"):
        return strict
    fallback = await reconcile(row, chats)
    return fallback if fallback.get("task_id") else strict


async def reconcile(row: Row, chats: set[str]) -> Row:
    """Факт к открытой карточке по проверяемому контексту или запись в памяти без задачи."""
    found = await match_card(row, chats)
    if found is None:
        return {"decision": "memory", "reason": "Служебное сообщение · открытой карточки по проверяемому "
                "контексту нет. Сохранено как факт, задача не создаётся"}
    card, basis = found
    reason = f"Служебное сообщение привязано к открытой карточке · основание: {basis}"
    digest = hashlib.sha256(f"{card}:{row['id']}".encode()).hexdigest()[:32]
    await post_message(room=office_room(), message_id="inbox-service-" + digest, from_agent="office_dashboard",
                       task_id=card, status="info",
                       body=reason + f". Источник: https://my.zapleo.com/#event:{row['id']}. Действий не выполнялось.")
    return {"decision": "action", "task_id": card, "reason": reason}
