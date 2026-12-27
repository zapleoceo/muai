"""DOT and Duet learn about stuck inputs from one private card. The owner is not disturbed."""

from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.inbox import jobs
from vera_shared.inbox.read_policy import Row
from vera_shared.inbox.runtime_rapid import handover
from vera_shared.inbox.wake import FAILED
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.intake_common import office_room
from vera_shared.room import task_open
from vera_shared.room.messages import add_message
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import failed, outage, owner_question, stuck
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
KEY = ("inbox", "stuck_signal")
RECIPIENTS = ("dot", "claude-duet")  # the only agents that lead private inputs
EVERY = timedelta(minutes=2)
GAP = timedelta(minutes=15)
# Older stuck inputs were already signalled while they were inside this scan.
SCAN = timedelta(days=2)
# A number is forgotten only after it has left the scan, so it cannot be signalled twice.
REMEMBER = SCAN + timedelta(hours=1)
SHOWN = 40
# The step of a card holds 2000 characters, the fixed text takes about 900 of them.
NAMES_CHARS = 800
LABELS = {
    "no_job": "нет задания диспетчера",
    "answer_unresolved": "ответ на вопрос не удалось применить",
    "no_attempt": "нет следующей попытки",
    "failed": "автоматические повторы исчерпаны",
    "delivery_failed": "доставка карточки прекращена после сбоев",
    "media_stalled": "распознавание фото или голоса не завершилось",
    failed.REVISIT: "повторный разбор открытого вопроса прекращён после сбоев",
    owner_question.STAGE: "вопрос не отправлен владельцу в Telegram, решить самим и ответить операцией "
                          "POST inbox/{номер}/clarification",
    owner_question.UNSURE: "неизвестно, дошёл ли вопрос до владельца",
}


def _name(item: Row) -> str:
    return item.get("name") or f"№{item['id']}"


def _mark(item: Row) -> str:
    return item.get("mark") or str(item["id"])


def _page(items: list[Row]) -> list[Row]:
    """As many as one card can name. The rest wait for the next card."""
    used, page = 0, []
    for item in items[:SHOWN]:
        used += len(_name(item)) + 2
        if page and used > NAMES_CHARS:
            break
        page.append(item)
    return page


def _step(fresh: list[Row], rest: int) -> str:
    counts = Counter(item["stage"] for item in fresh)
    stages = "; ".join(f"{LABELS.get(name, name)}: {n}" for name, n in counts.most_common())
    numbers = ", ".join(_name(item) for item in fresh)
    causes = "; ".join(sorted({item["why"] for item in fresh if item.get("why")})[:4])
    stages += f". Причины: {causes}" if causes else ""
    more = f" Ещё {rest} придут следующими карточками." if rest else ""
    return (f"Входящие не дошли до решения: {numbers}.{more} Этапы: {stages}. "
            "Найти причину, довести каждое до решения и записать итог здесь. Входящее после исправления "
            "запускает снова операция Пульта POST inbox/{номер}/retry, карточку без доставки взять самим или "
            "вернуть в доставку операцией POST inbox/delivery/{карточка}/retry. "
            "Сводка по этапам: операция Пульта GET inbox/flow. Содержимое смотреть во входящих Офиса. "
            "Владельцу передавать только то, что без него не решить.")


def _remembered(mark: Row, now: datetime) -> dict[str, str]:
    """Signalled numbers with the time each input was received."""
    sent = mark.get("sent") or dict.fromkeys(map(str, mark.get("ids") or []), jobs.stamp(now))
    return {ident: at for ident, at in sent.items() if at >= jobs.stamp(now - REMEMBER)}


async def _tell(db: AsyncSession, key: str) -> None:
    """A card about a broken delivery must not depend on that delivery, so it is also named directly."""
    try:
        async with db.begin_nested():
            for recipient in RECIPIENTS:
                await add_message(db, room=office_room(), message_id=f"{key}-{recipient}", task_id=key,
                                  from_agent="office_dashboard", to_agent=recipient, status="request",
                                  body="Доставка карточек сбоит. Возьмите эту карточку сами, не дожидаясь назначения.")
    except Exception as exc:
        # The card itself is worth more than the message about it.
        log.warning("direct notice of a failed delivery is lost: %s", type(exc).__name__)


async def signal(items: list[Row], now: datetime) -> str | None:
    """One card per batch of newly stuck numbers. A number is signalled once."""
    async with st.atomic(), st._use() as db:
        mark = await st.find(*KEY) or {}
        sent = _remembered(mark, now)
        for item in items:
            # While an item is still seen, its number is not forgotten.
            if (name := _mark(item)) in sent:
                sent[name] = max(sent[name], jobs.stamp(now - timedelta(seconds=item["age_s"])))
        fresh = [item for item in items if _mark(item) not in sent]
        opened = mark.get("opened")
        # Unsignalled numbers wait for the next card instead of a card every two minutes.
        if not fresh or (opened and datetime.fromisoformat(opened) > now - GAP):
            await st.put(*KEY, {**mark, "sent": sent, "checked": jobs.stamp(now)})
            return None
        # Only the numbers named in this card count as signalled.
        page = _page(fresh)
        fresh, rest = page, len(fresh) - len(page)
        # Not "vera-inbox-<n>": that prefix means one event number to delivery recovery and the feed.
        key = f"vera-inflow-stuck-{now:%Y%m%d-%H%M%S}"
        await task_open.open_in_session(
            db, room=office_room(), task_id=key, agent="office_dashboard",
            title=f"Застряли входящие · {len(fresh)}", project=handover.PRIVATE, priority=1,
            auto_pickup=True, responsible=SERVER_DISPATCHER, next_action=_step(fresh, rest))
        sent |= {_mark(item): jobs.stamp(now - timedelta(seconds=item["age_s"])) for item in fresh}
        await st.put(*KEY, {"sent": sent, "checked": jobs.stamp(now), "opened": jobs.stamp(now),
                            "task_id": key})
        if any(item["stage"] == "delivery_failed" for item in fresh):
            await _tell(db, key)
        return key


async def check() -> str | None:
    """Bounded by EVERY so the scan never runs on each 17 s catch-up pass."""
    now = utc_naive_now()
    checked = (await st.find(*KEY) or {}).get("checked")
    if checked and datetime.fromisoformat(checked) > now - EVERY:
        return None
    down = await outage.check(now, SCAN)
    # One card speaks for the whole outage, and its end repeats these inputs.
    ended = [item for item in await failed.find_failed(now, SCAN) if not (down and outage.spent(item))]
    waiting = [item for item in await stuck.find_stuck(SCAN) if item["stage"] != FAILED]
    unasked = await owner_question.find_unasked(now, SCAN)
    return await signal([*ended, *unasked, *waiting], now)
