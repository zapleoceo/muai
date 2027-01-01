"""Состояние одного прогона брокера и то, с чем карточка освобождается после него.
Без базы и сети: их вызывает broker_runs.py."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from vera_shared.office.executors.broker_branch import BranchState
from vera_shared.office.executors.broker_config import PROVIDERS
from vera_shared.office.executors.broker_port import (
    TERMINAL_EVENTS,
    BrokerEvent,
    BrokerRunRequest,
)
from vera_shared.office.executors.broker_pr import PullRequest, github_repos
from vera_shared.office.executors.broker_progress import (
    BASE_MOVED,
    UNCONFIRMED,
    RunOutcome,
    checkpoint_note,
    publication_line,
)
from vera_shared.office.executors.broker_return_kinds import Rework
from vera_shared.office.executors.broker_updates import CardUpdates
from vera_shared.office.executors.broker_usage import add_usage
from vera_shared.room.ci_wait import CiCheck

#: completed — не done: ветка и PR ждут проверки получателем запроса на выпуск, слияние — отдельный шаг
RELEASE_STATUS = {"completed": "blocked", "mismatch": "blocked"}
#: выход для карточки, чей прогон Офис сверить не может (broker_close.py)
CLOSE_HINT = "; once checked, the owner closes the run on the card page"

WORK_BOUNDS = TERMINAL_EVENTS | {"run.started", "run.waiting_quota"}


@dataclass(frozen=True)
class LeaseHolder:
    principal: str
    instance: str
    instance_id: str
    epoch: int
    capability: str


@dataclass(frozen=True)
class ModelPick:
    """С какой моделью ставится прогон. chosen — семейство, которое выбрал PM; why — почему не оно."""
    launched: str
    chosen: str | None = None
    why: str | None = None

    @property
    def note(self) -> str:
        if self.chosen is None:
            return ""
        return f". PM выбрал {self.chosen}, запущена {self.launched}" + (f": {self.why}" if self.why else "")


@dataclass
class ActiveRun:
    room: str
    task_id: str
    fencing: int
    run_id: int
    project_key: str = ""
    key: str = ""
    repo: str | None = None
    adopted: bool = False
    mismatch: str | None = None
    after_seq: int = 0
    extended_at: float = field(default_factory=time.monotonic)
    read_at: float = field(default_factory=time.monotonic)  # последний ответ брокера о событиях
    started: float = field(default_factory=time.monotonic)
    usage: dict[str, Any] = field(default_factory=dict)
    usage_seq: int = -1
    provider: str | None = None  # по типу исполнителя, который начал прогон
    bounds: dict[int, tuple[str, datetime | None]] = field(default_factory=dict)  # seq → граница работы
    base_branch: str = "master"
    publishing: dict | None = None
    published: dict | None = None
    branch_state: BranchState | None = None
    outcome: RunOutcome | None = None
    cancelled: bool = False
    stop_asked: bool = False
    card: dict[str, Any] | None = None
    rework: Rework | None = None
    retaken: bool = False
    pick: ModelPick | None = None  # модель новой постановки
    submitter: str | None = None  # чья это постановка, если её доводит другой исполнитель
    pr: PullRequest | None = None
    release_request: str | None = None
    ci: CiCheck | None = None  # предварительный CI сданного PR перед серверным выпуском
    request: BrokerRunRequest | None = None  # точный запрос: его повтор возвращает тот же прогон
    stale: str | None = None  # card_taken или card_changed: итог прогона карточке уже не нужен
    catch_up: bool = False  # подхвачен после перезапуска: прошлые события в карточку не пишутся
    unreadable: bool = False  # строка прогона в базе испорчена: карточка возвращается в очередь
    checks: int = 0  # неудачных сверок с Брокером подряд
    unclear_since: datetime | None = None
    next_check: datetime | None = None
    session: str | None = None  # сессия CLI, из session.assigned
    lost_run: int | None = None  # прерванный прогон, работу которого продолжает этот
    followed_by: ActiveRun | None = None  # кто продолжает этот прерванный прогон
    updates: CardUpdates = field(default_factory=CardUpdates)
    ready_sha: str | None = None
    checkpoint_block: str | None = None

    @property
    def resumed(self) -> bool:
        return self.request is not None and self.request.session_id is not None

    @property
    def active(self) -> bool:
        """The broker may still work on it: no terminal event, parked on quota, or a wrong repo."""
        return self.outcome is None or (self.outcome.kind in ("quota", "mismatch")
                                        and not self.cancelled)

    @property
    def publication(self) -> dict | None:
        """Итог отправки ветки. Отправка началась, а итога нет — это «не подтверждено»."""
        pub = self.published
        if pub is None and self.publishing is not None:
            pub = {**self.publishing, "error_class": UNCONFIRMED}
        if pub and pub.get("error_class") == UNCONFIRMED and self.branch_state == "confirmed":
            return {**pub, "error_class": None}
        return pub

    @property
    def base_moved(self) -> bool:
        """Продолжить ветку прошлого PR не вышло: следующий прогон начнёт с основной ветки."""
        return BASE_MOVED in (self.outcome and self.outcome.error_class,
                              (self.published or {}).get("error_class"))

    @property
    def may_have_branch(self) -> bool:
        pub = self.publication
        return bool(pub and pub.get("branch")) and self.branch_state != "absent"

    def end(self, outcome: RunOutcome | None) -> None:
        self.outcome = RunOutcome("mismatch", self.mismatch) if self.mismatch else outcome

    def _ready_problem(self, ready: dict) -> str | None:
        """Каталог прогона против записи владельца и цели PR. Записи владельца нет — `repo` прогона
        сверяется с целью PR; старые события брокера приходят без `repo`."""
        if self.project_key and ready.get("project_key") != self.project_key:
            return "каталог прогона — другого проекта"
        used = str(ready.get("repo") or "").casefold()
        checked = (self.repo or "").casefold()
        target = github_repos().get(self.project_key, "").casefold()
        if used and checked and used != checked:
            return "репозиторий прогона не совпал с проверенным"
        if checked and target and target != checked:
            return "репозиторий для PR не совпал с проверенным"
        if used and target and used != target:
            return "репозиторий прогона не совпал с целью PR"
        return None

    def work(self) -> list[list[str]] | None:
        """Отрезки работы по часам брокера: от run.started до терминала или ожидания квоты.
        None — хотя бы одна граница не записана, тогда время работы неизвестно."""
        spans: list[list[str]] = []
        begun: datetime | None = None
        for _, (kind, at) in sorted(self.bounds.items()):
            if spans and begun is None and kind != "run.started":
                continue  # отменён в ожидании квоты: последний отрезок уже закрыт
            if at is None or (kind == "run.started") != (begun is None) or (begun and at < begun):
                return None
            if begun is None:
                begun = at
            else:
                spans.append([t.replace(tzinfo=UTC).isoformat() for t in (begun, at)])
                begun = None
        return spans if spans and begun is None else None

    def note(self, event: BrokerEvent) -> None:
        if event.type in WORK_BOUNDS:
            # worker_lost пишет уборщик брокера: это время обнаружения, а не конец работы
            lost = event.payload.get("error_class") == "worker_lost"
            self.bounds[event.seq] = (event.type, None if lost else event.at)
        if event.type == "run.started":
            self.provider = PROVIDERS.get(str(event.payload.get("capability")), self.provider)
        if event.type == "office.update":
            self.updates.receive(event.seq, event.payload)
        elif event.type == "message.delta":
            self.updates.said(event.seq, event.payload.get("text"))
        elif event.type == "usage":
            self.add_usage(event.seq, event.payload)
        elif event.type == "session.assigned":
            self.session = str(event.payload.get("session_id") or "") or self.session
        elif event.type == "workspace.ready":
            self.base_branch = str(event.payload.get("branch") or self.base_branch)
            self.ready_sha = str(event.payload.get("head_sha") or "") if event.payload.get("branch") else None
            self.mismatch = self.mismatch or self._ready_problem(event.payload)
        elif event.type == "workspace.publishing":
            self.publishing = dict(event.payload)
        elif event.type == "workspace.published":
            self.published = dict(event.payload)

    def add_usage(self, seq: int, payload: dict) -> None:
        """A CLI may report several turns. A replayed page never adds the same turn twice."""
        if seq <= self.usage_seq:
            return
        self.usage_seq = seq
        add_usage(self.usage, payload, self.provider)


def with_publication(run: ActiveRun, kind: str, note: str) -> str:
    """Заметка, где первой стоит судьба ветки, при любом конце прогона."""
    reason = run.pr.reason if run.pr else None if kind == "completed" else f"run_{kind}"
    line = publication_line(run.publication, run.pr.url if run.pr else None, reason,
                            run.release_request, run.branch_state,
                            run.pr.notice if run.pr else None)
    return (f"{line} — {note}" if line else note)


def settled(run: ActiveRun, outcome: RunOutcome) -> tuple[str, str]:
    """Статус и заметка, с которыми карточка освобождается после конца прогона.
    Ветка, которая есть или может быть на GitHub, ждёт человека: повтор сделал бы вторую."""
    note = checkpoint_note(run.run_id, run.after_seq, outcome, result=run.updates.result)
    if run.checkpoint_block:
        return "blocked", with_publication(run, outcome.kind, run.checkpoint_block + ". " + note)
    status = "blocked" if run.may_have_branch else RELEASE_STATUS.get(outcome.kind, "open")
    if run.base_moved and outcome.kind == "completed":
        status = "open"
    return status, with_publication(run, outcome.kind, note)
