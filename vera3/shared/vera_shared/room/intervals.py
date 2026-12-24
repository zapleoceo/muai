"""Фактические интервалы выполнения задачи из журнала событий (для диаграммы Ганта).

Берутся только метки событий, `lease_until` и `now`; прошлое не достраивается.
Дорожка (lane) — пара агент+сессия. Событие без агента (`lease_expired`) закрывает все
открытые дорожки. `claimed` и `handoff_accept` закрывают чужие открытые дорожки.
Состояние меняют: claimed/resumed/unblocked/handoff_accept/ack_answer -> work;
paused, review, blocked/question, waiting; progress/heartbeat/rebind лишь открывают work, если
дорожка пуста или срок waiting истёк, и не выводят из паузы, проверки и блока. released/done/lease_expired закрывают.
Конец открытого отрезка: аренда жива (`lease_until > now`) — `now`, иначе `lease_until`,
если он позже начала, иначе последнее событие (нулевой отрезок отбрасывается). `waiting`
режется по `until_seconds` из `data`; провал между этим сроком и следующим событием той же
дорожки — `unknown` (единственное место, где он рисуется).
Владение и работа различаются, когда карточка выдана вместе с другими (`batch` у взятия) или за это владение сессия
отметила начало своего прогона (`run_spans`). Тогда `work` только от записанного начала до записанного конца. Остальное
время начатой карточки `held`, прогон без конца `unknown`. Карточка из пачки до первой отметки (`work_start`) `reserved`.
Если аренда кончилась молча или её снял владелец, после последнего события исполнителя `unknown`.
Без колонок `start_marks` правило не действует.
Пустые продления аренды в журнал не пишутся, `heartbeat` есть только у продления, которое меняет
сессию держателя или приходит первым после срока waiting (`task_lease.renewal_note`).
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from vera_shared.room.run_spans import (
    LEASES,
    LEFT,
    TAKEN,
    TAKEN_AWAY,
    RunSpan,
    read_runs,
)

WORK, PAUSED, REVIEW, BLOCKED, WAITING, UNKNOWN, RESERVED, HELD = (
    "work", "paused", "review", "blocked", "waiting", "unknown", "reserved", "held")
SEGMENT_KINDS = (WORK, PAUSED, REVIEW, BLOCKED, WAITING, UNKNOWN, RESERVED, HELD)

_TO_WORK = {"claimed", "resumed", "unblocked", "handoff_accept", "ack_answer"}
_OPEN_WORK = {"progress", "heartbeat", "rebind"}
_STATE = {"paused": PAUSED, "review": REVIEW, "blocked": BLOCKED, "question": BLOCKED,
          "waiting": WAITING}

_Lane = tuple[str, str]


@dataclass(frozen=True)
class Segment:
    agent: str
    session: str
    kind: str
    start: datetime
    end: datetime
    unfinished: bool = False  # inside a run whose end is not recorded

    @property
    def holding(self) -> bool:
        """Time a started card was in hand without a stop. Not a proof of work."""
        return self.kind in (WORK, HELD) or self.unfinished


@dataclass
class _Open:
    kind: str
    start: datetime
    cap: datetime | None = None


def _cap(e: Any) -> datetime | None:
    secs = (getattr(e, "data", None) or {}).get("until_seconds")
    if isinstance(secs, int | float) and not isinstance(secs, bool) and secs > 0:
        return e.at + timedelta(seconds=secs)
    return None


class _Builder:
    def __init__(self) -> None:
        self.out: list[Segment] = []
        self.open: dict[_Lane, _Open] = {}
        self.gap_from: dict[_Lane, datetime] = {}
        # the lease in force. Only a card of a batch or one with a recorded run is `tracked`
        self.batch: str | None = None
        self.measured = False
        self.fence: int | None = None
        self.holder: str | None = None
        self.seen: datetime | None = None  # the last event of the holder
        self.begun: set[str] = set()  # batches in which the start is confirmed

    @property
    def tracked(self) -> bool:
        return self.measured or self.batch is not None

    def lease(self, lane: _Lane, e: Any) -> None:
        self.batch, self.fence, self.holder = getattr(e, "batch", None), getattr(e, "fencing_token", None), e.agent
        if self.tracked and e.kind == "rebind":
            # the same work goes on under a new session, a pause included
            for other in [x for x in self.open if x != lane]:
                cur = self.open[other]
                self.close(other, e.at)
                self.open.setdefault(lane, _Open(cur.kind, e.at, cur.cap))

    def confirms(self, e: Any) -> bool:
        return bool(self.tracked and getattr(e, "confirmed", False) and e.fencing_token == self.fence)

    def lost(self, lane: _Lane, at: datetime) -> None:
        """The lease ran out in silence: what went on after the last sign of the holder is not known."""
        cur = self.open.get(lane)
        if cur and self.tracked and cur.kind == HELD and self.seen and self.seen < at:
            self.close(lane, max(self.seen, cur.start))
            self.add(lane, UNKNOWN, max(self.seen, cur.start), at)
        else:
            self.close(lane, at)

    def add(self, lane: _Lane, kind: str, start: datetime, end: datetime) -> None:
        if end > start:
            self.out.append(Segment(lane[0], lane[1], kind, start, end))

    def close(self, lane: _Lane, at: datetime, *, keep_gap: bool = False) -> None:
        cur = self.open.pop(lane, None)
        if cur is None:
            return
        end = min(at, cur.cap) if cur.cap else at
        self.add(lane, cur.kind, cur.start, end)
        if keep_gap and cur.cap and cur.cap < at:
            self.gap_from[lane] = cur.cap

    def start(self, lane: _Lane, kind: str, e: Any) -> None:
        gap = self.gap_from.pop(lane, None)
        if gap is not None:
            self.add(lane, UNKNOWN, gap, e.at)
        self.open[lane] = _Open(kind, e.at, _cap(e) if kind == WAITING else None)


def _apply(b: _Builder, e: Any, measured: bool) -> None:
    if e.kind in TAKEN_AWAY and b.tracked:
        for lane in list(b.open):
            (b.close if e.agent == b.holder else b.lost)(lane, e.at)
        b.batch, b.measured = None, False
        return
    if e.kind in LEFT:
        for lane in ([(e.agent, e.session or "")] if e.agent else list(b.open)):
            (b.lost if e.kind == "lease_expired" else b.close)(lane, e.at)
        b.batch, b.measured = None, False
        return
    if not e.agent:
        return
    lane = (e.agent, e.session or "")
    if e.kind in TAKEN:
        for other in [x for x in b.open if x != lane]:
            (b.lost if e.kind == "claimed" else b.close)(other, e.at)
        b.measured = measured
    if e.kind in LEASES:
        b.lease(lane, e)
    if e.agent == b.holder:
        b.seen = e.at
    if (confirmed := b.confirms(e)) and b.batch:
        b.begun.add(b.batch)
    cur = b.open.get(lane)
    target = WORK if e.kind in _TO_WORK else _STATE.get(e.kind)
    if target is None and (e.kind in _OPEN_WORK or confirmed) and (
            cur is None or cur.kind == RESERVED or (cur.kind == WAITING and cur.cap and e.at >= cur.cap)):
        target = WORK
    if target == WORK and b.tracked:
        if e.agent != b.holder:  # the owner lets the card go on, he does not do the work
            b.close(lane, e.at)
            return
        target = RESERVED if b.batch and b.batch not in b.begun else HELD
    if target is None or (cur and cur.kind == target and target != WAITING):
        return
    if cur:
        b.close(lane, e.at, keep_gap=True)
    b.start(lane, target, e)


def _with_runs(seg: Segment, runs: list[RunSpan]) -> Iterable[Segment]:
    """Runs over the holding. The later fact wins: a run lifts an earlier pause, a pause noted during it stays."""
    mine = [r for r in runs if r.agent == seg.agent and (seg.kind == HELD or seg.start < r.start)]
    edges = {at for r in mine for at in (r.start, r.end) if at and seg.start < at < seg.end}
    at = seg.start
    for end in sorted({*edges, seg.end}):
        run = next((r for r in mine if r.covers(at)), None)
        kind = seg.kind if run is None else WORK if run.stopped else UNKNOWN
        yield replace(seg, kind=kind, start=at, end=end, unfinished=run is not None and not run.stopped)
        at = end


def build_segments(events: Iterable[Any], *, now: datetime,
                   lease_until: datetime | None = None) -> list[Segment]:
    """События упорядочены по id; datetime — наивный UTC. Нет событий — нет отрезков."""
    b = _Builder()
    last: datetime | None = None
    events = list(events)
    runs, measured = read_runs(events)
    for place, e in enumerate(events):
        _apply(b, e, place in measured)
        last = e.at
    live = lease_until is not None and lease_until > now
    for lane, cur in list(b.open.items()):
        if live:
            b.close(lane, now)
        elif lease_until is not None and lease_until > cur.start:
            b.lost(lane, lease_until)
        else:
            b.lost(lane, last or cur.start)
    out = [part for seg in b.out for part in _with_runs(seg, runs)] if runs else b.out
    return sorted(out, key=lambda s: (s.start, s.agent, s.session))
