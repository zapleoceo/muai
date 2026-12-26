"""Когда очередь старых операций вправе звать модель: сначала код, затем один разбор на группу похожих."""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from vera_shared.finance.recipient_name import identifies, numbered
from vera_shared.inbox.policy import Policy
from vera_shared.timeutil import utc_naive_now

from dashboard.console.financier import (
    backlog_answers,
    resume,
    review_memory,
    suggestion_groups,
    suggestions,
)
from dashboard.console.financier.matching import account_group

MODEL, KNOWN, ANSWERED, NO_DATA, WAIT = "model", "known_group", "group_answer", "no_data", "wait"
OWN_TRANSFER = "own_transfer"
BY_CODE = "by_code"  # код объяснил операцию сам (`by_code`)
UNDONE = "undone"  # владелец отменил запись по правилу: вопрос задаёт код


def rules_version(policy: Policy) -> str:
    return suggestions.fingerprint(policy.receipt)[:8]


def exhausted(memory: dict[str, Any] | None) -> bool:
    """Предел попыток исчерпан, пауза ещё не прошла. Запись остаётся в очереди."""
    return (memory is not None and memory["outcome"] == "error" and memory["attempts"] >= review_memory.MAX_ATTEMPTS
            and utc_naive_now() - memory["updated_at"] < review_memory.RETRY_AFTER)


def by_code(tx: dict[str, Any], found: Any, answered: set[str]) -> str | None:
    """Решение без модели и без памяти о группах, либо None. Одно и то же для прохода и для отчёта `dry_run`."""
    if found.evidence:
        return None
    if not found.searched:
        return WAIT  # источник чеков недоступен: «нет данных» ещё не установлено
    group = account_group(tx)
    if group is None:
        return NO_DATA
    return ANSWERED if group in answered else None


Known = tuple[dict[str, Any] | None, bool]


async def known_group(tx: dict[str, Any], refs: set[str], found: Any) -> Known | None:
    """Группу похожих уже разбирали: о ком ещё можно спросить и отказывался ли владелец отвечать. None — не разбирали."""
    group = None if found.evidence else account_group(tx)
    if not group:
        return None
    memory = await review_memory.seen(group)
    if memory and memory["outcome"] == "done" and memory["fingerprint"] == rules_version(found.policy):
        return await backlog_answers.remainder(refs, tx)
    return None


async def by_group(tx: dict[str, Any], refs: set[str], found: Any) -> tuple[str, dict[str, Any] | None]:
    """Общее решение дневного прохода и движка: новая операция разобранной группы входит в её открытый вопрос без модели
    (KNOWN). Войти некуда — она разбирается, а после отказа владельца или без имени получателя её спросит код. Группу не
    разбирали: один разбор сразу обо всех похожих. Очередь старых решает так же, со своими пределами (`Gate.decide`)."""
    if known := await known_group(tx, refs, found):
        rest, refused = known
        plain = identifies(tx["counterparty_raw"]) and not (refused or numbered(tx["counterparty_raw"]))
        if rest and plain and not await suggestion_groups.group_open(rest):
            return MODEL, rest
        return KNOWN, rest
    return MODEL, None if found.evidence else await backlog_answers.similar(refs, tx)


@dataclass
class Gate:
    left: int  # сколько разборов моделью ещё можно начать за проход
    answered: set[str] = field(default_factory=set)  # группы, где владелец уже ответил: их операции в общем предложении
    failed: bool = False  # модель недоступна или ответила негодно: в этом проходе больше не тратим попытки
    busy: set[str] = field(default_factory=set)  # группы, чей разбор уже ждёт ответа Брокера
    group: str | None = None

    async def decide(self, tx: dict[str, Any], refs: set[str], found: Any, *,
                     resumed: bool = False) -> tuple[str, dict[str, Any] | None]:
        """`resumed` — задание уже у Брокера: предел новых разборов его не останавливает, сбой модели откладывает."""
        # Своё основание у операции (платёж плана, чек, кандидат) — разбирается отдельно, не как часть группы.
        self.group = None if found.evidence else account_group(tx)
        decision = by_code(tx, found, self.answered)
        if decision:
            return decision, None
        if known := await known_group(tx, refs, found):
            return KNOWN, known[0]
        if self.group and (self.group in self.busy or exhausted(await review_memory.seen(self.group))):
            return WAIT, None
        if self.failed or (self.left <= 0 and not resumed):
            return WAIT, None
        return MODEL, await backlog_answers.similar(refs, tx) if self.group else None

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
            self.failed = True
            if group:
                await review_memory.remember(group, rules_version(found.policy), "error")
            raise
        if group:
            await review_memory.remember(group, rules_version(found.policy), "done")
