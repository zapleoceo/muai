"""Формы запроса и ответа /search."""
from __future__ import annotations

from time import monotonic
from typing import Any, Literal

from pydantic import BaseModel, Field, PrivateAttr
from vera_shared.search_client import SEARCH_DEADLINE_S


class ConversationCtx(BaseModel):
    """Идентификатор разговора — чтобы поиск сам достал историю из БД."""
    chat_id: int
    user_id: int | None = None


class HistoryItem(BaseModel):
    role: str  # "user" | "vera"
    content: str


class SearchQuery(BaseModel):
    q: str = Field(min_length=1, max_length=4000)
    limit: int = Field(default=15, ge=1, le=100)
    #: Прямая передача истории (legacy/dashboard)
    history: list[HistoryItem] = Field(default_factory=list)
    #: Правильный путь — бот передаёт chat_id, историю тянет сам поиск
    conversation: ConversationCtx | None = None
    #: ReAct-цикл с вызовом инструментов. По умолчанию включён.
    use_agent: bool = True
    max_steps: int = Field(default=6, ge=1, le=10)
    #: Фильтр по людям / виду / периоду (`vera_shared.links.filters.to_dict`): сужает
    #: кандидатов ДО ранжирования. Неверный фильтр — 422, а не молча пустой ответ.
    filters: dict[str, Any] | None = None
    #: Короткий справочный голосовой вопрос: один быстрый вызов LLM без поиска
    #: (`brain_search.quick`); отказ — маркер `QUICK_DECLINE`.
    quick: bool = False
    #: Только найденные события, без синтеза ответа LLM: та же выборка и ранжирование,
    #: `answer` пустой. Для сервисов, которым нужны сами записи (SIM: память СимДимы,
    #: таймаут в секунды, а синтез идёт десятки секунд). `quick` важнее.
    retrieve_only: bool = False
    #: Модель только по очереди памяти (`vera_shared.memory.model`), без общей capability и
    #: коннекторов; отказ очереди — `answer` пустой, события остаются.
    memory_only: bool = False
    #: Бюджет времени выборки (`brain_search.budget`). "live" — только по явному
    #: запросу живого вызова (звонок SIM): полнотекст и ANN под потолком 2 с,
    #: превышение обедняет выдачу. По умолчанию выдача полная.
    budget: Literal["default", "live"] = "default"
    #: Конец общего срока: отсчёт с разбора запроса, `model_copy` его сохраняет.
    _ends_at: float = PrivateAttr(default_factory=lambda: monotonic() + SEARCH_DEADLINE_S)

    def time_left(self) -> float:
        return max(0.0, self._ends_at - monotonic())


class SearchResult(BaseModel):
    event_id: int
    source: str
    source_url: str | None = None
    occurred_at: str
    content_preview: str
    importance: int | None
    score: float


class AnswerResponse(BaseModel):
    answer: str
    results: list[SearchResult]
    provider: str | None
    cost_usd: float
    history_used: int = 0
    agent_steps: int = 0
    agent_trace: list[dict[str, Any]] = Field(default_factory=list)
