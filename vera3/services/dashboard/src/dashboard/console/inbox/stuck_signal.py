"""DOT and Duet learn about stuck inputs from one private card. The owner is not disturbed."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta

from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.intake_common import office_room
from vera_shared.room import task_open
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import handover, jobs, stuck
from dashboard.console.inbox.policy import Row
from dashboard.console.studio_team import state as st

KEY = ("inbox", "stuck_signal")
EVERY = timedelta(minutes=2)
GAP = timedelta(minutes=15)
# Older stuck inputs were already signalled while they were inside this scan.
SCAN = timedelta(days=2)
REMEMBER = 2000
SHOWN = 40
LABELS = {
    "no_job": "нет задания диспетчера",
    "answer_unresolved": "ответ владельца не удалось применить",
    "no_attempt": "нет следующей попытки",
    "slow_lane": "автоматические повторы исчерпаны",
    "media_stalled": "распознавание фото или голоса не завершилось",
}


def _step(fresh: list[Row], rest: int) -> str:
    counts = Counter(item["stage"] for item in fresh)
    stages = "; ".join(f"{LABELS.get(name, name)}: {n}" for name, n in counts.most_common())
    numbers = ", ".join(f"№{item['id']}" for item in fresh)
    more = f" Ещё {rest} придут следующими карточками." if rest else ""
    return (f"Входящие не дошли до решения: {numbers}.{more} Этапы: {stages}. "
            "Найти причину, довести каждое до решения и записать итог здесь. "
            "Сводка по этапам: операция Пульта GET inbox/flow. Содержимое смотреть во входящих Офиса. "
            "Владельцу передавать только то, что без него не решить.")


async def signal(items: list[Row], now: datetime) -> str | None:
    """One card per batch of newly stuck numbers. A number is signalled once."""
    async with st.atomic(), st._use() as db:
        mark = await st.find(*KEY) or {}
        sent = list(mark.get("ids") or [])
        known = set(sent)
        fresh = [item for item in items if item["id"] not in known]
        opened = mark.get("opened")
        # Unsignalled numbers wait for the next card instead of a card every two minutes.
        if not fresh or (opened and datetime.fromisoformat(opened) > now - GAP):
            await st.put(*KEY, {**mark, "checked": jobs.stamp(now)})
            return None
        # Only the numbers named in this card count as signalled.
        fresh, rest = fresh[:SHOWN], len(fresh[SHOWN:])
        # Not "vera-inbox-<n>": that prefix means one event number to delivery recovery and the feed.
        key = f"vera-inflow-stuck-{now:%Y%m%d-%H%M%S}"
        await task_open.open_in_session(
            db, room=office_room(), task_id=key, agent="office_dashboard",
            title=f"Застряли входящие · {len(fresh)}", project=handover.PRIVATE, priority=1,
            auto_pickup=True, responsible=SERVER_DISPATCHER, next_action=_step(fresh, rest))
        await st.put(*KEY, {"ids": (sent + [item["id"] for item in fresh])[-REMEMBER:],
                            "checked": jobs.stamp(now), "opened": jobs.stamp(now), "task_id": key})
        return key


async def check() -> str | None:
    """Bounded by EVERY so the scan never runs on each 17 s catch-up pass."""
    now = utc_naive_now()
    checked = (await st.find(*KEY) or {}).get("checked")
    if checked and datetime.fromisoformat(checked) > now - EVERY:
        return None
    return await signal(await stuck.find_stuck(SCAN), now)
