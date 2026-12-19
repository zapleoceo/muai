"""Шаги разбора и замер SLA от получения входящего (T1 §4.3, §13.3).

Часы идут от `received_at` входящего, а не от момента, когда служба его взяла: задержка
доставки до службы тоже входит в SLA. Шаг — `{at, step, state, ms, detail}`: тот же вид,
что у `inbox_items.steps` (I1, `vera_shared.inbox.repo.add_step`), плюс короткий код в
`detail`. В `detail` только коды и имена моделей — ни текста сообщения, ни ответов
поставщиков.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from vera_shared.timeutil import utc_naive_now

# Решение владельца #13630: цель SLA диспетчера — 1 минута от получения (было 15 с по T1 §4.3).
SLA_MS = 60_000
DETAIL_CHARS = 80
SLA_STATES = ("in_time", "late", "breach_model", "breach_queue")


@dataclass
class Trace:
    received_at: datetime
    clock: Callable[[], datetime] = utc_naive_now
    steps: list[dict[str, Any]] = field(default_factory=list)

    def elapsed_ms(self) -> int:
        return max(0, int((self.clock() - self.received_at).total_seconds() * 1000))

    def left_s(self, until_ms: int) -> float:
        """Сколько секунд осталось до отметки `until_ms` от получения."""
        return (until_ms - self.elapsed_ms()) / 1000

    def add(self, step: str, state: str, detail: str | None = None) -> None:
        now = self.clock()
        self.steps.append({
            "at": now.isoformat(timespec="milliseconds") + "Z",
            "step": step,
            "state": state,
            "ms": max(0, int((now - self.received_at).total_seconds() * 1000)),
            "detail": (detail or "")[:DETAIL_CHARS] or None,
        })


def sla_state(decision_ms: int, breach: str | None) -> str:
    """Срыв очереди или модели называется прямо; иначе — уложились ли в SLA_MS (1 мин)."""
    if breach in ("breach_model", "breach_queue"):
        return breach
    return "in_time" if decision_ms <= SLA_MS else "late"
