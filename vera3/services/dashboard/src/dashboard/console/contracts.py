"""Типы JSON-ответов пульта: то, на что опирается интерфейс."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, SerializerFunctionWrapHandler, model_serializer
from vera_shared.office.batch_stages import StageName
from vera_shared.redact_view import redact_view
from vera_shared.room.attention import BoardStage
from vera_shared.room.personal import is_personal
from vera_shared.room.privacy import may_name


class Availability(BaseModel):
    """`available=False` — бэкенда этапа ещё нет; интерфейс не выдумывает данные."""
    available: bool
    stage: str | None = None


class BoardActionView(BaseModel):
    role: str
    actor: str | None
    availability: Literal["leased", "reserved", "configured", "unknown"]
    condition: str | None


class ExecutorView(BaseModel):
    """Исполнитель для показа; None означает, что в паспорте этого нет."""
    name: str | None = None
    model: str | None = None


class Holder(BaseModel):
    agent: str
    session: str | None
    account: str | None
    lease_until: datetime | None
    #: регистрация держателя, та же метка, что в сводке; None — аренда без экземпляра
    reference: str | None = None
    passport: ExecutorView | None = None


class JanitorNote(BaseModel):
    """Последний вердикт сторожа карточек; applied=False — только «сделал бы» (observe)."""
    verdict: str
    verdict_label: str
    reason: str
    applied: bool
    at: datetime


class WaitsFor(BaseModel):
    """Кого или чего ждёт карточка (docs/agents-now.md). Пустые поля: сервер этого не знает
    или не вправе назвать, например карточку другой области."""
    kind: Literal["owner", "agent", "task", "time", "ci", "external"]
    agent: str | None = None
    session: str | None = None
    task_id: str | None = None
    task_room: str | None = None
    task_number: int | None = None
    task_title: str | None = None
    task_status: str | None = None
    since: datetime | None = None
    check: str | None = None


class BatchStage(BaseModel):
    """Что происходит с карточкой, которую выдали вместе с другими (docs/office-batches.md)."""
    stage: StageName
    since: datetime | None = None
    reported: bool = False
    after: list[str] = []
    after_hidden: bool = False  # впереди есть карточка, номер которой не называем
    overdue: bool = False  # очередь подошла давно, а начало ничем не подтверждено


# check: у проверяющего; passed: принята и ждёт выпуска
ReviewPlace = Literal["check", "passed"]
WaitBasis = Literal["missing", "quota"]


class PublicRouteCard(BaseModel):
    """Only non-personal, nameable card details for the shared Office route."""
    room: str
    task_id: str
    title: str

    @classmethod
    def from_task(cls, card: Any, title: str | None = None) -> PublicRouteCard | None:
        if is_personal(card) or not may_name(card):
            return None
        if redact_view(card.room) != card.room or redact_view(card.task_id) != card.task_id:
            return None
        return cls(room=card.room, task_id=card.task_id, title=redact_view(title or card.title or card.task_id))


class CardStep(BaseModel):
    """Шаг большой работы внутри карточки: его пишет и отмечает исполнитель."""
    text: str
    done: bool = False
    ref: str | None = None


class QueueItem(BaseModel):
    task_number: int | None = None
    public_route: PublicRouteCard | None = None
    revisions: list[dict[str, Any]] | None = None
    room: str
    task_id: str
    title: str
    project: str | None
    area: Literal["work", "personal"]
    priority: int
    state: str
    board_stage: BoardStage | None = None
    board_action: BoardActionView | None = None
    estimate_pending: bool = False
    pm_work_estimate: dict[str, Any] | None = None
    state_label: str
    attention_reason: str | None = None
    state_since: datetime | None
    waiting_until: datetime | None = None
    wait_elapsed: bool = False
    # Срок ожидания вышел, а карточке мешает другое. Записанная причина остаётся в attention_reason.
    # У остальных карточек поля в ответе нет.
    wait_obstacle: str | None = None
    # закрыта за последние 24 ч по часам сервера — одно правило для сводки и доски
    closed_24h: bool = False
    created_at: datetime | None = None
    # ждёт ответа на вопрос, а не, например, проверки доставки голосового результата
    asks_owner: bool
    question_with: str | None = None  # кто отвечает вместо владельца: PM либо Duet и Dot
    owner_signal: Literal["question", "deferred"] | None = None
    snoozed_until: datetime | None = None
    next_checkpoint_at: datetime | None = None
    age_s: int | None
    progress_text: str | None
    progress_age_s: int | None
    # Когда сделана последняя запись. Нет записи — нет и поля.
    progress_at: datetime | None = None
    holder: Holder | None
    responsible: str | None = None
    # паспорт ответственного; пусто, если имя не нашлось или принадлежит разным агентам
    assignee: ExecutorView | None = None
    assignment_reason: str | None = None
    next_step: str | None
    # последняя оценка остатка работы агента; у закрытых пусто
    remaining_hours: float | None = None
    forecast_at: datetime | None = None
    janitor: JanitorNote | None = None
    # Оба поля заполняют только доска и её дельта; в остальных ответах они пустые.
    waits_for: WaitsFor | None = None
    # когда карточку взял нынешний держатель
    held_since: datetime | None = None
    # Только у карточек, выданных вместе с другими. У остальных поля в ответе нет.
    batch: BatchStage | None = None
    # Связки доски (docs/console-board-cards.md): общая пачка нынешней аренды и открытые карточки, которых ждёт эта.
    batch_id: str | None = None
    depends_on: list[str] | None = None
    # Шаги большой работы. У карточки без шагов поля в ответе нет.
    steps: list[CardStep] | None = None
    # Где работа, сданная на проверку. У остальных поля в ответе нет.
    review: ReviewPlace | None = None
    # Только у карточки со сроком ожидания без законного основания (docs/office-wait-reason.md):
    # missing — причина не записана, quota — записан лишь лимит исполнителя.
    wait_basis: WaitBasis | None = None

    @model_serializer(mode="wrap")
    def _without_empty(self, dump: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = dump(self)
        for key in ("task_number", "batch", "review", "wait_basis", "wait_obstacle", "revisions", "board_stage", "board_action", "forecast_at",
                    "assignment_reason", "pm_work_estimate", "progress_at", "batch_id", "depends_on", "steps"):
            if data.get(key) is None:
                data.pop(key, None)
        return data


class QueueView(BaseModel):
    generated_at: datetime
    tab: str
    counts: dict[str, int]
    # закрыто за сутки по областям (all/work/personal), посчитано до обрезки списка done
    done_day: dict[str, int] = {}
    # Область → проект → закрыто за сутки. Пустая строка обозначает задачи без проекта.
    done_projects: dict[str, dict[str, int]] = {}
    items: list[QueueItem]
    completed_count: int | None = None
    # курсор журнала до чтения: дельта `queue/changes?since=` начинается с него
    cursor: int | None = None


class QueueChanges(BaseModel):
    """Дельта очереди (docs/console-live-store.md). full — перечитать `queue` целиком."""
    generated_at: datetime
    cursor: int
    full: bool = False
    items: list[QueueItem] = []
    removed: list[list[str]] = []
    done_day: dict[str, int] = {}
    done_projects: dict[str, dict[str, int]] = {}
    completed_count: int | None = None


class CompletedQueue(BaseModel):
    items: list[QueueItem]
    total: int | None = None
    next: str | None = None


class EventView(BaseModel):
    id: int
    at: datetime
    kind: str
    agent: str | None
    session: str | None = None
    text: str | None
    data: dict[str, Any] | None


class AnswerView(BaseModel):
    text: str
    by: str
    at: datetime


class QuestionView(BaseModel):
    qid: int
    asked_by: str
    question: str
    asked_at: datetime
    status: str
    answers: list[AnswerView]
    answered_instead: str | None = None  # the agent whose answer the owner may still replace


class OwnerQuestion(BaseModel):
    room: str
    task_id: str
    title: str
    qid: int
    asked_by: str
    question: str
    asked_at: datetime


class OwnerQuestions(BaseModel):
    items: list[OwnerQuestion]


class HandoffOptions(BaseModel):
    version: int
    recipients: list[str]


class EstimatePoint(BaseModel):
    at: datetime
    agent: str | None
    hours: float
    previous: float | None = None
    reason: str | None = None


class WaitTime(BaseModel):
    kind: str
    seconds: int


class EstimateView(BaseModel):
    """Оценка собственной работы агента (docs/agent-room.md). Ожидание — отдельно."""
    closed: bool = False
    first_hours: float | None = None
    remaining_seconds: int | None = None  # None: no recorded work to compare the estimate with
    unmarked_seconds: int = 0  # in hand after the estimate without a record: the remainder is an upper bound
    ready_at: datetime | None = None
    waits: list[WaitTime] = []
    history: list[EstimatePoint] = []


class HoldingView(BaseModel):
    """`card_coverage.holding_row`: the time in hand, recorded work, waits and the rest. None is unknown."""
    seconds: int
    marked: int | None
    waited: int
    unmarked: int | None
    at_least: bool


class PerformerView(BaseModel):
    """First and last moment with the card in hand. Pauses between them are not listed."""
    name: str
    agent: str
    since: datetime
    until: datetime


class LinkedCard(BaseModel):
    """needs: эта карточка ждёт её; blocks: она ждёт эту; duplicate: эта повторяет её; duplicated_by: она повторяет эту."""
    room: str
    task_id: str
    title: str
    number: int | None = None
    status: str
    relation: Literal["needs", "blocks", "related", "duplicate", "duplicated_by"]


class CommentView(BaseModel):
    id: int
    at: datetime | None
    text: str | None
    rework: bool = False


class TaskCard(BaseModel):
    task_number: int | None = None
    linked: list[LinkedCard] = []
    performers: list[str] = []
    performed: list[PerformerView] = []
    work_seconds: int | None = None  # only recorded runs, None without one
    work_partial: bool = False
    work_paused: int = 0  # a pause was recorded during a confirmed run: inside `work_seconds`, a conflict
    holding: HoldingView | None = None
    tokens: int | None = None
    tokens_uncertain: bool = False
    tokens_partial: bool = False  # a part of the cache was not reported: a lower bound
    estimate_hours: float | None = None
    estimate: EstimateView = EstimateView()
    handoff: HandoffOptions | None = None
    question_close_version: int | None = None
    item: QueueItem
    note: str | None
    brief: str | None = None  # ТЗ, отчёты и выпуск его не меняют
    comments: list[CommentView] = []
    full_brief: str | None = None  # only when `item.next_step` holds just the beginning
    responsible: str | None
    owner: str | None
    created_by: str
    created_at: datetime | None
    waiting_until: datetime | None
    waiting_reason: str | None
    personal: bool = False
    actions: list[str]
    events: list[EventView]
    questions: list[QuestionView]


class StageSla(BaseModel):
    target_s: int
    total: int
    within: int
    pending_late: int
    closed_unconfirmed: int = 0
    share_pct: float | None


class SlaView(BaseModel):
    inbox: StageSla | None = None
    development: StageSla | None = None
    window_days: int
    target_s: int
    target_pct: int
    measured: Literal["first_claim", "office_accept"]
    total: int
    claimed: int
    within: int
    share_pct: float | None
    median_s: float | None
    p95_s: float | None


GuardMode = Literal["off", "observe", "enforce"]


class Guard(BaseModel):
    """Поля совпадают с `list_guards` / `guard_history` ограничителей E7."""
    guard_key: str
    title: str
    why: str
    mode: GuardMode
    enforceable: bool = False
    version: int
    changed_by: str
    reason: str
    updated_at: datetime


class GuardChange(BaseModel):
    guard_key: str
    version: int
    mode: GuardMode
    prev_mode: GuardMode | None
    changed_by: str
    reason: str
    rollback_of: int | None
    at: datetime


class GuardHit(BaseModel):
    """Строка журнала «здесь бы сработал»: кто, какое действие, по какой задаче и почему."""
    guard_key: str
    actor: str
    action: str
    room: str | None
    task_id: str | None
    # имя агента и название карточки для экрана; у рабочей карточки названия нет
    who: str | None = None
    title: str | None = None
    reason: str
    at: datetime


class GuardsView(Availability):
    items: list[Guard] = []
    history: list[GuardChange] = []
    hits: list[GuardHit] = []
    hits_next: int | None = None  # курсор следующей страницы срабатываний
