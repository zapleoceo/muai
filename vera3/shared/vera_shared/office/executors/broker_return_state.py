"""Состояние карточки после её журнала: берёт ли её серверный исполнитель и что узнаёт доработка."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime

from vera_shared.office.executors.broker_answers import ANSWER_REWORK
from vera_shared.office.executors.broker_return_kinds import FROM_BASE, Handed, Rework

SUBMITTED = ("работа сдана: её вернёт красный CI, возврат PM, ответ на вопрос карточки, возврат на доработку "
             "или человек")
FAILED = "прогон этого исполнителя уже сорвался: ждёт нового возврата или человека"
AUTHOR_FIRST = "возвращённую работу первым исправляет тот, кто её сдал"


@dataclass
class PickupReturns:
    """После последнего возврата карточки человеком. codes: fencing аренды → причина.
    barred — чей прогон сорвался, by_broker — последнюю версию сдал серверный
    исполнитель, submitted — работа сдана и не возвращена, returned_id — событие последнего возврата,
    rework — доработка открыта и ещё не сдана, reworks — которая она у карточки,
    remarks — её замечания, handed — последняя сданная версия,
    base_moved — ветка прошлого PR изменилась под прогоном этой доработки,
    author — кому красный CI вернул его сдачу, до author_until карточка ждёт его."""
    codes: dict[int, str] = field(default_factory=dict)
    barred: frozenset[str] = frozenset()
    paused_until: dict[str, datetime] = field(default_factory=dict)
    by_broker: bool = False
    submitted: bool = False
    returned_id: int = 0
    rework: bool = False
    reworks: int = 0
    remarks: tuple[str, ...] = ()
    handed: Handed | None = None
    base_moved: bool = False
    author: str | None = None
    author_until: datetime | None = None
    why: str | None = None  # причина возврата автору, если это не красный CI (замечания сообщением)

    def times(self, codes: Iterable[str], *, besides: int) -> int:
        wanted = set(codes)
        return sum(code in wanted for fence, code in self.codes.items() if fence != besides)

    def refusal(self, principal: str, now: datetime) -> str | None:
        """Почему исполнитель не берёт карточку сейчас, одной строкой; None — берёт."""
        if self.submitted:
            return SUBMITTED
        if principal in self.barred:
            return FAILED
        if self.kept_for(now) not in (None, principal):
            return AUTHOR_FIRST
        return self.resting(principal, now)

    def kept_for(self, now: datetime) -> str | None:
        """Чью сдачу вернул красный CI, пока карточка ждёт этого исполнителя."""
        return self.author if self.author_until is not None and now < self.author_until else None

    def resting(self, principal: str, now: datetime) -> str | None:
        """Пауза после временного возврата действует и для карточки со своим прогоном."""
        until = self.paused_until.get(principal)
        if until is not None and now < until:
            return f"пауза после временного возврата до {until:%d.%m %H:%M} UTC"
        return None

    def refuses(self, principal: str, now: datetime) -> bool:
        return self.refusal(principal, now) is not None

    def rework_brief(self) -> Rework | None:
        """Что прогон-доработка узнаёт о прошлой сдаче; None — это не доработка."""
        if not self.rework:
            return None
        past = ("Ветка и PR прошлой сдачи не записаны: сверь сделанное по истории карточки."
                if self.handed is None else
                f"Прошлая сдача: {self.handed.line}. {FROM_BASE}")
        why = self.why or ("CI исходного PR красный" if self.author else "после проверки")
        unsent = self.handed if self.handed and not self.handed.pr and ANSWER_REWORK in self.remarks else None
        return Rework(f"Это доработка №{self.reworks}, {why}. {past}" if self.author else
                      f"Это доработка №{self.reworks} {why}. {past}", self.remarks,
                      self.handed.pr if self.handed else None, self.base_moved,
                      branch=unsent.branch if unsent else None, sha=unsent.sha if unsent else None,
                      session=self.handed.session if self.author and self.handed else None, author=self.author)
