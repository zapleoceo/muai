"""`GET /console/api/stuck`: честное «Застряли» дашборда (K3). Только чтение."""
from __future__ import annotations

from collections import Counter
from datetime import datetime

from pydantic import BaseModel
from vera_shared.timeutil import utc_naive_now

from dashboard.console import stuck
from dashboard.console.areas import area_of, load_rules
from dashboard.console.contracts import QueueItem
from dashboard.console.queue_view import queue_item
from dashboard.console.waits import item_stages
from dashboard.tasks_service import TaskItem, load_open

LIST_LIMIT = 50
AREAS = ("all", "work", "personal")


class StuckGroup(BaseModel):
    key: str
    label: str
    count: int


class StuckArea(BaseModel):
    """Точные числа по области; `items` — самые давние застрявшие этой области (до LIST_LIMIT),
    отобранные уже после фильтра по области, поэтому `count` и список согласованы при любой выборке."""
    count: int
    groups: list[StuckGroup]
    items: list[QueueItem]


class StuckView(BaseModel):
    """`areas[all|work|personal]`: сумма групп области равна числу её открытых карточек."""
    after_s: int
    areas: dict[str, StuckArea]


def _area_view(pairs: list[tuple[TaskItem, str]], now: datetime, rules) -> StuckArea:
    counts = Counter(group for _, group in pairs)
    found = sorted((i for i, g in pairs if g == stuck.STUCK), key=lambda i: stuck.last_event(i) or now)
    return StuckArea(
        count=len(found), groups=[StuckGroup(key=k, label=label, count=counts[k])
                                  for k, label in stuck.GROUPS if k != stuck.RESERVED or counts[k]],
        items=[queue_item(i, now, rules) for i in found[:LIST_LIMIT]])


async def stuck_view() -> StuckView:
    now = utc_naive_now()
    # A heartbeat can change updated_at without a corresponding task event.
    items = await load_open(now, fresh=True)
    rules = load_rules()
    pairs = stuck.assign(items, now, await item_stages(items, now))
    return StuckView(after_s=int(stuck.STUCK_AFTER.total_seconds()), areas={
        name: _area_view([p for p in pairs if name == "all" or area_of(p[0].row, rules) == name],
                         now, rules)
        for name in AREAS})
