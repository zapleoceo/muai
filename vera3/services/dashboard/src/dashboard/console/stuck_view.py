"""`GET /console/api/stuck`: честное «Застряли» дашборда (K3). Только чтение."""
from __future__ import annotations

from pydantic import BaseModel
from vera_shared.timeutil import utc_naive_now

from dashboard.console import stuck
from dashboard.console.areas import load_rules
from dashboard.console.contracts import QueueItem
from dashboard.console.queue_view import queue_item
from dashboard.tasks_service import load_tabs

LIST_LIMIT = 50


class StuckGroup(BaseModel):
    key: str
    label: str
    count: int


class StuckView(BaseModel):
    """`count` — все застрявшие, `items` — самые давние (до LIST_LIMIT). `groups` — куда ушли
    остальные открытые карточки: сумма групп равна числу открытых карточек."""
    after_s: int
    count: int
    groups: list[StuckGroup]
    items: list[QueueItem]


async def stuck_view() -> StuckView:
    now = utc_naive_now()
    tabs = await load_tabs(now)
    counts, found = stuck.classify([*tabs["me"], *tabs["work"]], now)
    rules = load_rules()
    return StuckView(
        after_s=int(stuck.STUCK_AFTER.total_seconds()), count=len(found),
        groups=[StuckGroup(key=k, label=label, count=counts[k]) for k, label in stuck.GROUPS],
        items=[queue_item(i, now, rules) for i in found[:LIST_LIMIT]])
