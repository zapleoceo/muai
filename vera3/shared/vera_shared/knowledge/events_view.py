"""Событие `events` глазами очереди знаний: ключ, готовность, ревизия и вход отсева. Без базы."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parseaddr
from typing import Any

from vera_shared.events.visibility import HIDDEN_STATUS
from vera_shared.ingest.envelope import message_body
from vera_shared.knowledge.queue import Mutation, SourceRef, digest, revision_of
from vera_shared.knowledge.sift import SiftInput, Signal
from vera_shared.redact_cut import mask_then_cut
from vera_shared.text_chunks import llm_excerpt

#: Разбор закончен: важность известна, событие видно поиску.
READY_STATUSES = frozenset({"done", "dead"})
#: Скрыто владельцем или заменено более новой записью памяти: для слоя знаний это отзыв.
WITHDRAWN_STATUSES = frozenset({HIDDEN_STATUS, "superseded"})
#: `events.importance` — 0-100, ядро очереди считает в 0-5: порог 3 соответствует 60.
_IMPORTANCE_STEP = 20


def event_key(source: str, account: str | None, event_id: str) -> str:
    """Пробелы срезаются, как в `SourceRef`: ключ не зависит от того, откуда его посчитали."""
    return digest(source.strip(), (account or "").strip() or None, event_id.strip())[:32]


def scope_account(source: str, account: str | None, board: str | None) -> str:
    """Чем источник включают и выключают. У Trello это доска: логин в `account` у всех досок один."""
    return ((board if source == "trello" else account) or "").strip()


@dataclass(frozen=True)
class EventHead:
    """То, что можно прочесть до решения по источнику: ни текста, ни метаданных, ни разбора."""
    row_id: int
    source: str
    account: str | None
    event_id: str
    status: str
    board: str | None = None

    @property
    def scope(self) -> str:
        return scope_account(self.source, self.account, self.board)


@dataclass(frozen=True, kw_only=True)
class EventView(EventHead):
    """Событие целиком. Собирается только для открытого источника."""
    occurred_at: datetime
    text: str = field(default="", repr=False)
    transcript: str | None = field(default=None, repr=False)
    importance: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict, repr=False)
    triage: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def ref(self) -> SourceRef:
        return SourceRef(self.source, self.account, self.event_id,
                         revision_of(self.text, self.transcript or ""))

    @property
    def core_importance(self) -> int | None:
        return None if self.importance is None else self.importance // _IMPORTANCE_STEP


def _sender(view: EventView) -> str | None:
    if view.source == "gmail":
        return parseaddr(str(view.metadata.get("from") or ""))[1] or None
    return str(view.metadata.get("sender_username") or "").strip() or None


def _is_bot(view: EventView, sender: str | None) -> bool:
    if view.source == "gmail":
        return False
    return str(view.metadata.get("is_bot")).lower() == "true" or (sender or "").lower().endswith("bot")


def _signal(view: EventView) -> Signal | None:
    found = view.triage.get("signals")
    kinds = {s.get("type") for s in found if isinstance(s, dict)} if isinstance(found, list) else set()
    return Signal.DECISION if "decision" in kinds else None


def sift_input(view: EventView, mutation: Mutation, answers: bool = False) -> SiftInput:
    """`answers` — событие отвечает на вопрос (`answers.answering_rows`).

    Текст без шапки ингестора, у длинного — начало и конец: отсев не должен занимать воркер надолго."""
    meta, sender = view.metadata, _sender(view)
    bulk = meta.get("bulk")
    return SiftInput(
        text=mask_then_cut(message_body(view.text), llm_excerpt),
        mutation=mutation,
        sender=sender,
        chat_username=str(meta.get("chat_username") or "") or None,
        chat_title=str(meta.get("chat_title") or "") or None,
        sender_is_bot=_is_bot(view, sender),
        list_unsubscribe=isinstance(bulk, list) and "list-unsubscribe" in bulk,
        importance=view.core_importance,
        signal=_signal(view),
        answers_question=answers,
    )
