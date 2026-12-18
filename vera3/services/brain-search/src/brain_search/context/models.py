"""Формы /context/event и /context/transaction (контракт T1 §11, часть V1)."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

DEFAULT_BUDGET_MS = 1500
MAX_BUDGET_MS = 5000


class EventContextQuery(BaseModel):
    event_id: int = Field(ge=1)
    #: сколько сообщений той же переписки до события
    before: int = Field(default=10, ge=0, le=50)
    budget_ms: int = Field(default=DEFAULT_BUDGET_MS, ge=100, le=MAX_BUDGET_MS)


class ThreadItem(BaseModel):
    event_id: int
    at: str
    author: str | None
    text: str


class Author(BaseModel):
    entity_id: int
    name: str
    #: связь с владельцем из графа (client_of, boss_of…), «owner» — пишет сам владелец
    role: str | None
    last_contact_at: str | None


class Related(BaseModel):
    event_id: int
    at: str
    source: str
    text: str


class EventContext(BaseModel):
    event_id: int
    source: str
    thread: list[ThreadItem]
    author: Author | None
    related: list[Related]
    open_tasks: list[str]
    #: журнал действий владельца (092) ведёт часть D2; до неё список пуст
    owner_actions: list[dict] = Field(default_factory=list)
    degraded: bool


class TransactionQuery(BaseModel):
    amount: Decimal = Field(gt=0)
    currency: str = Field(min_length=1, max_length=8)
    at: datetime
    direction: Literal["in", "out"]
    counterparty_raw: str | None = Field(default=None, max_length=200)
    window_days: int = Field(default=3, ge=0, le=14)
    limit: int = Field(default=10, ge=1, le=50)
    budget_ms: int = Field(default=DEFAULT_BUDGET_MS, ge=100, le=MAX_BUDGET_MS)


class Match(BaseModel):
    #: «exact» — та же сумма и валюта; «amount» — то же число без валюты или с другой
    amount: Literal["exact", "amount"]
    date: float
    counterparty: bool


class Candidate(BaseModel):
    event_id: int
    at: str
    source: str
    match: Match
    score: float
    excerpt: str


class TransactionContext(BaseModel):
    candidates: list[Candidate]
    degraded: bool
