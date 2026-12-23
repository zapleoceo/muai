"""PM groups related queue cards into packages. Pure and read-only: nothing is claimed here.

A package is only a proposal. Every card keeps its own id, priority, holder, lease and fencing;
a card counts as taken only after its own confirmed claim (`pm_batch_assign.accept`).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256

FINAL = ("done", "cancelled")
MAX_CARDS = 5
SMALL_HOURS = 2.0


@dataclass(frozen=True)
class Card:
    task_id: str
    project: str | None
    status: str = "open"
    priority: int = 2
    depends_on: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    estimate_hours: float | None = None
    lease_holder: str | None = None
    lease_until: datetime | None = None
    fencing_token: int | None = None
    paused: bool = False
    area_allowed: bool = True
    release: bool = False
    acceptance: str = ""

    def live_lease(self, now: datetime) -> bool:
        return bool(self.lease_holder and self.lease_until and self.lease_until > now)

    def small(self) -> bool:
        return self.estimate_hours is None or self.estimate_hours <= SMALL_HOURS


@dataclass(frozen=True)
class Package:
    package_id: str
    cards: tuple[Card, ...]
    sequential: bool
    release: bool

    @property
    def task_ids(self) -> tuple[str, ...]:
        return tuple(c.task_id for c in self.cards)

    @property
    def projects(self) -> frozenset[str | None]:
        """Shared files can join cards of two projects; the executor then needs both grants."""
        return frozenset(c.project for c in self.cards)

    @property
    def priority(self) -> int:
        return min(c.priority for c in self.cards)


@dataclass
class Grouping:
    packages: list[Package] = field(default_factory=list)
    waiting: dict[str, str] = field(default_factory=dict)


def component(path: str) -> str:
    """Two top segments name the component: `vera3/shared/...` and `vera3/services/x/...`."""
    parts = [p for p in path.strip("/").split("/") if p]
    if len(parts) >= 3 and parts[1] in ("services", "shared"):
        return "/".join(parts[:3])
    return "/".join(parts[:2]) or path


def package_id(task_ids: list[str]) -> str:
    return "pkg-" + sha256("\n".join(sorted(task_ids)).encode()).hexdigest()[:12]


def _excluded(card: Card, done: set[str], now: datetime,
              pending: dict[str, str]) -> str | None:
    if card.status in FINAL:
        return "завершена"
    if card.live_lease(now):
        return f"живая аренда у {card.lease_holder}"
    if card.status != "open":
        return f"статус {card.status}"
    if not card.area_allowed:
        return "область не разрешена"
    if card.paused:
        return "пауза или ожидание"
    unmet = [d for d in card.depends_on if d not in done]
    if unmet:
        return "ждёт зависимости: " + ", ".join(sorted(unmet))
    if card.task_id in pending:
        return f"уже в пакете {pending[card.task_id]} без подтверждения"
    return None


def _groups(cards: list[Card]) -> list[list[Card]]:
    parent = {c.task_id: c.task_id for c in cards}

    def root(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    owner: dict[tuple[str, str], str] = {}
    for c in cards:
        keys = [("c", f"{c.project}|{component(p)}") for p in c.paths]
        keys += [("f", p) for p in c.paths]
        for key in keys:
            if key in owner:
                parent[root(c.task_id)] = root(owner[key])
            else:
                owner[key] = c.task_id
    out: dict[str, list[Card]] = {}
    for c in cards:
        out.setdefault(root(c.task_id), []).append(c)
    return list(out.values())


def _shares_files(group: list[Card]) -> bool:
    seen: set[str] = set()
    for c in group:
        if seen & set(c.paths):
            return True
        seen |= set(c.paths)
    return False


def _order(c: Card) -> tuple[int, str]:
    return (c.priority, c.task_id)


def _chunks(group: list[Card]) -> list[list[Card]]:
    """Large cards go alone; small cards go together, at most MAX_CARDS per package."""
    ordered = sorted(group, key=_order)
    big = [[c] for c in ordered if not c.small()]
    small = [c for c in ordered if c.small()]
    return [small[i:i + MAX_CARDS] for i in range(0, len(small), MAX_CARDS)] + big


def group_cards(cards: list[Card], *, now: datetime, done: set[str] | None = None,
                pending: dict[str, str] | None = None) -> Grouping:
    """Split the queue into packages. `done`: finished task ids outside the list.
    `pending`: task id -> package still waiting for confirmation (never duplicated)."""
    finished = set(done or ()) | {c.task_id for c in cards if c.status == "done"}
    result = Grouping()
    eligible: list[Card] = []
    for c in sorted(cards, key=_order):
        reason = _excluded(c, finished, now, pending or {})
        if reason:
            result.waiting[c.task_id] = reason
        else:
            eligible.append(c)
    for group in _groups(eligible):
        sequential = _shares_files(group)
        chunks = _chunks(group)
        if sequential and len(chunks) > 1:
            first, rest = chunks[0], [c for chunk in chunks[1:] for c in chunk]
            pid = package_id([c.task_id for c in first])
            for c in rest:
                result.waiting[c.task_id] = f"общие файлы: после пакета {pid}"
            chunks = [first]
        for chunk in chunks:
            ids = [c.task_id for c in chunk]
            result.packages.append(Package(
                package_id=package_id(ids), cards=tuple(chunk),
                sequential=sequential and len(chunk) > 1,
                release=any(c.release for c in chunk)))
    result.packages.sort(key=lambda p: (p.priority, p.package_id))
    return result
