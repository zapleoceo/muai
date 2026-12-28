"""«Застряли» честно (T1 §13.3, решение владельца: порог 1 ч для всех карточек).

Застряла только карточка, у которой нет ни одной объявленной причины ждать: вопроса владельцу,
паузы, срока ожидания, незакрытой зависимости, передачи. Всё остальное названо своим именем,
чтобы число «застряли» не включало то, что на самом деле ждёт.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timedelta

from vera_shared.office.batch_stages import NOT_STARTED
from vera_shared.room import release_queue
from vera_shared.room.attention import (
    ANSWERED,
    BLOCKED,
    CANCELLED,
    DONE,
    HANDOFF_PENDING,
    IN_PROGRESS,
    LEASE_EXPIRED,
    NEEDS_OWNER,
    PAUSED,
    RECOVERY_HOLD,
    STALE_PROGRESS,
    UNASSIGNED,
)

from dashboard.console.contracts import BatchStage
from dashboard.tasks_service import TaskItem

STUCK_AFTER = timedelta(hours=1)
STUCK, RESERVED = "stuck", "reserved"
# Порядок и подписи групп на дашборде; «stuck» первой, остальное — то, что в неё не входит.
GROUPS: tuple[tuple[str, str], ...] = (
    (STUCK, "застряли"), ("fresh", "в работе, свежие"), ("owner", "ждут владельца"),
    ("progress", "проверить прогресс"),
    (RESERVED, "выданы, не начаты"),
    ("until", "ждут срока"), ("card", "ждут другую карточку"), ("paused", "на паузе"),
    ("blocked", "заблокированы"), ("handoff", "ждут приёма"), ("answered", "ответ получен"))
_CANDIDATES = {UNASSIGNED, IN_PROGRESS, STALE_PROGRESS, LEASE_EXPIRED}
_BY_STATE = {NEEDS_OWNER: "owner", RECOVERY_HOLD: "owner", PAUSED: "paused", BLOCKED: "blocked",
             HANDOFF_PENDING: "handoff", ANSWERED: "answered"}


def _last_event(item: TaskItem) -> datetime | None:
    row, att = item.row, item.attention
    # у свободной карточки прошлый прогресс не важен: отсчёт с момента, когда её отпустили
    if att.state == UNASSIGNED:
        return att.since
    return row.last_progress_at or att.since


def open_ids(items: list[TaskItem]) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for item in items:
        if item.attention.state not in (DONE, CANCELLED):
            found.setdefault(item.row.room, set()).add(item.row.task_id)
    return found


def bucket(item: TaskItem, open_cards: dict[str, set[str]], now: datetime,
           batch: BatchStage | None = None) -> str | None:
    """Группа карточки или None для закрытой. batch: её этап, если её выдали вместе с другими."""
    row, att = item.row, item.attention
    if att.state in (DONE, CANCELLED):
        return None
    if (getattr(row, "waiting_decision_owner", None) == "owner" and row.waiting_until
            and row.waiting_reason and not getattr(item, "voice_delivery", None)):
        return "owner"
    if getattr(att, "owner_paused", False) and att.state != NEEDS_OWNER:
        return "paused"
    if getattr(att, "question_blocked", False):
        return "blocked"
    if release_queue.overdue(row, now):
        return STUCK  # срок получателя выпуска вышел, никто не взял
    if att.state in _BY_STATE:
        return _BY_STATE[att.state]
    # срок ожидания важнее держателя: у карточки без аренды он тоже законная причина ждать
    if row.waiting_until is not None and row.waiting_until > now:
        return "until"
    if {str(d) for d in row.depends_on or []} & open_cards.get(row.room, set()) - {row.task_id}:
        return "card"
    if att.state not in _CANDIDATES:
        return "fresh"
    if batch and batch.stage in NOT_STARTED and att.state in (IN_PROGRESS, STALE_PROGRESS):
        # молчание первой на очереди считается с её очереди, у остальных оно законно
        late = batch.stage == "next" and batch.since is not None and now - batch.since >= STUCK_AFTER
        return "progress" if late else RESERVED
    last = _last_event(item)
    if last is None or now - last < STUCK_AFTER:
        return "fresh"
    # Живую аренду проверяет сторож. На столе отделяем её от задач без исполнителя.
    return "progress" if att.state in (IN_PROGRESS, STALE_PROGRESS) else STUCK


def assign(items: list[TaskItem], now: datetime,
           batches: Mapping[tuple[str, str], BatchStage] | None = None) -> list[tuple[TaskItem, str]]:
    """Открытые карточки с группой. Зависимости считаются по всем карточкам сразу,
    поэтому разбивать по областям нужно после, а не до."""
    open_cards = open_ids(items)
    pairs = [(item, bucket(item, open_cards, now, (batches or {}).get((item.row.room, item.row.task_id))))
             for item in items]
    return [(item, group) for item, group in pairs if group is not None]


def last_event(item: TaskItem) -> datetime | None:
    return _last_event(item)


def classify(items: list[TaskItem], now: datetime) -> tuple[dict[str, int], list[TaskItem]]:
    """(число карточек по группам, застрявшие — давно без событий первыми)."""
    pairs = assign(items, now)
    counts = Counter(group for _, group in pairs)
    stuck = [item for item, group in pairs if group == STUCK]
    stuck.sort(key=lambda i: _last_event(i) or now)
    return {key: counts[key] for key, _ in GROUPS}, stuck
