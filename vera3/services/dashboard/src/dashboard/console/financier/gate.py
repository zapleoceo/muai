"""Когда нужна модель и как разбор попадает к ней: сначала код, один разбор на группу похожих, событие движка."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from vera_shared.finance.explain_questions import SHOP
from vera_shared.finance.recipient_name import identifies, numbered
from vera_shared.inbox.policy import Policy
from vera_shared.timeutil import utc_naive_now

from dashboard.console.department import store
from dashboard.console.financier import (
    backlog_answers,
    deps_ledger,
    review_memory,
    suggestion_groups,
    suggestions,
)
from dashboard.console.financier.matching import account_group
from dashboard.console.studio_team import state as st

ID = "finance"
TRANSACTION, EVENT = "transaction", "event"
BACKLOG = "financier-backlog"  # метка вызовов очереди старых в учёте Брокера
MODEL, KNOWN, ANSWERED, NO_DATA, WAIT = "model", "known_group", "group_answer", "no_data", "wait"
OWN_TRANSFER = "own_transfer"
BY_CODE = "by_code"  # код объяснил операцию сам (`by_code`)
UNDONE = "undone"  # владелец отменил запись по правилу: вопрос задаёт код


class Deferred(Exception):
    """Разбор передан модели или ждёт паузы после сбоя. Итога ещё нет, сбоем это не считается."""


def rules_version(policy: Policy) -> str:
    return suggestions.fingerprint(policy.receipt)[:8]


def model_group(tx: dict[str, Any], found: Any) -> str | None:
    """Текст назначения вне покупки по карте требует отдельного решения по операции."""
    individual = tx.get("op_type") != SHOP and bool(str(tx.get("description") or "").strip())
    return None if found.evidence or individual else account_group(tx)


def by_code(tx: dict[str, Any], found: Any, answered: set[str]) -> str | None:
    """Решение без модели и без памяти о группах, либо None. Одно и то же для прохода и для отчёта `dry_run`."""
    if found.evidence:
        return None
    if not found.searched:
        return WAIT  # источник чеков недоступен: «нет данных» ещё не установлено
    group = account_group(tx)
    if group is None:
        return NO_DATA
    if model_group(tx, found) is None:
        return None
    return ANSWERED if group in answered else None


Known = tuple[dict[str, Any] | None, bool]


async def known_group(tx: dict[str, Any], refs: set[str], found: Any) -> Known | None:
    """Группу похожих уже разбирали: о ком ещё можно спросить и отказывался ли владелец отвечать. None — не разбирали."""
    group = model_group(tx, found)
    if not group:
        return None
    memory = await review_memory.seen(group)
    if memory and memory["outcome"] == "done" and memory["fingerprint"] == rules_version(found.policy):
        return await backlog_answers.remainder(refs, tx)
    return None


async def by_group(tx: dict[str, Any], refs: set[str], found: Any) -> tuple[str, dict[str, Any] | None]:
    """Общее решение дневного прохода и движка: новая операция разобранной группы входит в её открытый вопрос без модели
    (KNOWN). Войти некуда — она разбирается, а после отказа владельца или без имени получателя её спросит код. Группу не
    разбирали: один разбор сразу обо всех похожих. Очередь старых решает так же, но сначала кодом (`Engine.decide`)."""
    if known := await known_group(tx, refs, found):
        rest, refused = known
        plain = identifies(tx["counterparty_raw"]) and not (refused or numbered(tx["counterparty_raw"]))
        if rest and plain and not await suggestion_groups.group_open(rest):
            return MODEL, rest
        return KNOWN, rest
    return MODEL, None if model_group(tx, found) is None else await backlog_answers.similar(refs, tx)


def _over(row: dict[str, Any]) -> bool:
    return row["state"] not in st.ACTIVE


@dataclass
class Engine:
    """Куда проход отдаёт разбор, который код не решил: событие роли движка, по одному на вход.

    У очереди старых (`backlog`) свои ответы владельца по группам и группы, чей разбор уже ждёт модель."""

    backlog: bool = False
    answered: set[str] = field(default_factory=set)
    busy: set[str] = field(default_factory=set)

    async def decide(self, tx: dict[str, Any], refs: set[str], found: Any) -> tuple[str, dict[str, Any] | None]:
        if decision := by_code(tx, found, self.answered):
            return decision, None
        if known := await known_group(tx, refs, found):
            return KNOWN, known[0]
        # Своё основание у операции (платёж плана, чек, кандидат) — разбирается отдельно, не как часть группы.
        return MODEL, None if model_group(tx, found) is None else await backlog_answers.similar(refs, tx)

    async def put(self, kind: str, key: str, payload: dict[str, Any]) -> None:
        """Событие ждёт или в работе — оно одно. Закончилось, а вход всё ещё ждёт — его берёт следующее.

        Событие, которое движок или Брокер не довёл до конца, повторяется после растущей паузы и без предела."""
        # Not at the top: this import loads the whole console.
        from dashboard.console.department import roles

        key = f"{'backlog' if self.backlog else 'review'}:{key}"
        ref, payload, failed = key, {**payload, "backlog": self.backlog}, 0
        while True:
            row = await roles.enqueue(ID, "finance", kind, ref, payload)
            if not _over(row):
                return
            if row["state"] != "done":
                failed += 1
                ended = datetime.fromisoformat(row["at"]).astimezone(UTC).replace(tzinfo=None)
                if review_memory.resting(failed, ended, utc_naive_now()):
                    raise Deferred
            ref = f"{key}:{row['id']}"


async def engine(refs: set[str], *, backlog: bool = False, answered: set[str] | None = None) -> Engine:
    """Проход начинается с групп, чей разбор уже у модели: вторая операция группы второго разбора не получает."""
    ids = sorted(await waiting(backlog=True) | await waiting(backlog=False))
    rows = await deps_ledger.transactions(refs, ids=ids, limit=len(ids)) if ids else []
    return Engine(backlog, answered or set(), {group for tx in rows if (group := account_group(tx))})


async def waiting(*, backlog: bool) -> set[int]:
    """Операции, чьи события движка ещё не закончены: проход их не трогает."""
    return {row["data"]["payload"]["tx_id"] for row in await store.rows(states=st.ACTIVE)
            if row["agent"] == ID and row["kind"] == TRANSACTION and row["data"]["payload"]["backlog"] == backlog}
