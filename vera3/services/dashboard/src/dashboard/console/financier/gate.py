"""Когда очередь старых операций вправе звать модель: сначала код, затем один разбор на группу похожих."""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from vera_shared.inbox.policy import Policy
from vera_shared.timeutil import utc_naive_now

from dashboard.console.financier import backlog_queue, resume, suggestions

MODEL, KNOWN, NO_DATA, WAIT = "model", "known_group", "no_data", "wait"


def rules_version(policy: Policy) -> str:
    return suggestions.fingerprint(policy.receipt)[:8]


def group_of(tx: dict[str, Any]) -> str | None:
    """Похожие — тот же контрагент, валюта и направление. Без контрагента группы нет."""
    name = " ".join((tx.get("counterparty_raw") or "").split()).casefold()
    if not name:
        return None
    side = "in" if float(tx["amount"]) > 0 else "out"
    return f"group:{suggestions.fingerprint(name, side, (tx.get('currency') or '').upper())}"


def exhausted(memory: dict[str, Any] | None) -> bool:
    """Предел попыток исчерпан, пауза ещё не прошла. Запись остаётся в очереди."""
    return (memory is not None and memory["outcome"] == "error" and memory["attempts"] >= suggestions.MAX_ATTEMPTS
            and utc_naive_now() - memory["updated_at"] < suggestions.RETRY_AFTER)


@dataclass
class Gate:
    left: int  # сколько разборов моделью ещё можно начать за проход
    busy: set[str] = field(default_factory=set)  # группы, чей разбор уже ждёт ответа Брокера
    group: str | None = None

    async def decide(self, tx: dict[str, Any], refs: set[str], found: Any) -> tuple[str, dict[str, Any] | None]:
        # Своё основание у операции (платёж плана, чек, кандидат) — разбирается отдельно, не как часть группы.
        self.group = None if found.evidence else group_of(tx)
        if not found.evidence and not found.searched:
            return WAIT, None  # источник чеков недоступен: «нет данных» ещё не установлено
        if self.group is None and not found.evidence:
            return NO_DATA, None
        if self.group:
            memory = await suggestions.seen(self.group)
            if memory and memory["outcome"] == "done" and memory["fingerprint"] == rules_version(found.policy):
                return KNOWN, None
            if self.group in self.busy or exhausted(memory):
                return WAIT, None
        if self.left <= 0:
            return WAIT, None
        return MODEL, await backlog_queue.similar(refs, tx) if self.group else None

    @asynccontextmanager
    async def model(self, found: Any) -> AsyncIterator[None]:
        self.left -= 1
        group = self.group
        try:
            yield
        except resume.Deferred:
            if group:
                self.busy.add(group)
            raise
        except Exception:
            self.left = 0  # модель недоступна или ответила негодно: в этом проходе больше не тратим попытки
            if group:
                await suggestions.remember(group, rules_version(found.policy), "error")
            raise
        if group:
            await suggestions.remember(group, rules_version(found.policy), "done")
