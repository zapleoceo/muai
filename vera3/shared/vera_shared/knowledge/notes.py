"""Разделы тем Wiki и записи в них: правила без базы. Запросы — `notes_repo`.

Запись — это то, что человек подтвердил: без подтверждения и источника она не принимается. Факт, заметка и
гипотеза — разные виды, смешивать их нельзя. Личный раздел отмечается при создании, до первой записи, и потом
не меняется. Читать и писать разделы могут только владелец и подтверждённые личные агенты (Дуэт, DOT):
остальным закрыто всё, личное и неличное, пока владелец не решит иначе.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from vera_shared.knowledge.queue import digest
from vera_shared.knowledge.scope import Reader

MAX_TITLE = 120
MAX_BODY = 4000
MAX_LABEL = 160
MAX_REASON = 200
#: Сколько записей поиск и страница отдают за раз.
MAX_PAGE = 50

_SPACES = re.compile(r"\s+")


class Kind(StrEnum):
    FACT = "fact"
    NOTE = "note"
    HYPOTHESIS = "hypothesis"


class Source(StrEnum):
    EVENT = "event"
    OWNER_STATEMENT = "owner_statement"


class NoteError(ValueError):
    """Запрос не принят. `code` — короткая причина для ответа агенту, без текста записей."""
    code = "invalid"


class Refused(PermissionError):
    """Нет права: роль, личная отметка, закрытый источник. Что именно закрыто, не уточняется."""


class NotFound(NoteError):
    code = "not_found"


class Stale(NoteError):
    """Запись уже изменили: человек правил не ту версию, которую видел."""
    code = "stale_version"


class Conflict(NoteError):
    code = "conflict"


class Duplicate(NoteError):
    """Такая запись в разделе уже есть: новая не создаётся."""
    code = "duplicate"

    def __init__(self, note_id: str) -> None:
        super().__init__("the same note already exists in this section")
        self.note_id = note_id


@dataclass(frozen=True)
class SourceIn:
    """Откуда запись. У события — его номер; у слова владельца — короткая метка «когда и где сказано»."""
    kind: Source
    event_id: int | None = None
    label: str | None = None
    event_fingerprint: str | None = None


@dataclass(frozen=True)
class Actor:
    """Кто работает: имя для журнала и роль читателя, уже проверенная выше."""
    name: str
    reader: Reader


@dataclass(frozen=True)
class SectionView:
    id: int
    topic_key: str
    title: str
    personal: bool
    created_at: datetime
    notes: tuple[NoteView, ...] = field(default=(), repr=False)
    #: Записи, чей источник сейчас закрыт или пропал: посчитаны, не показаны.
    closed: int = 0


@dataclass(frozen=True)
class NoteView:
    note_id: str
    kind: Kind
    version: int
    status: str
    text: str = field(repr=False)
    source: dict[str, object]
    updated_at: datetime


def may_use(reader: Reader) -> bool:
    """Разделы читают и пишут только владелец и личные агенты. Расширяет это только решение владельца."""
    return reader in (Reader.OWNER, Reader.PERSONAL_AGENT)


def require(actor: Actor) -> None:
    if not may_use(actor.reader):
        raise Refused("wiki sections are closed for this role")




def squash(text: str) -> str:
    return _SPACES.sub(" ", text).strip()


def norm_title(title: str) -> str:
    """Название раздела без регистра и лишних пробелов: по нему ищется дубль."""
    clean = squash(title).casefold()
    if not clean or len(clean) > MAX_TITLE:
        raise NoteError(f"title must be 1..{MAX_TITLE} characters")
    return clean


def clean_title(title: str) -> str:
    norm_title(title)
    return squash(title)


def clean_body(body: str) -> str:
    clean = body.strip()
    if not clean or len(clean) > MAX_BODY:
        raise NoteError(f"text must be 1..{MAX_BODY} characters")
    return clean


def clean_reason(reason: str | None, *, required: bool = False) -> str | None:
    clean = squash(reason or "")
    if required and not clean:
        raise NoteError("a reason is required")
    if len(clean) > MAX_REASON:
        raise NoteError(f"reason is longer than {MAX_REASON} characters")
    return clean or None


def clean_kind(kind: str) -> Kind:
    try:
        return Kind(kind)
    except ValueError:
        raise NoteError("kind must be fact, note or hypothesis") from None


def clean_source(source: SourceIn) -> SourceIn:
    if source.kind is Source.EVENT:
        if source.event_id is None or source.event_id < 1:
            raise NoteError("an event source needs event_id")
        return SourceIn(Source.EVENT, source.event_id, event_fingerprint=source.event_fingerprint)
    label = squash(source.label or "")
    if not label or len(label) > MAX_LABEL:
        raise NoteError(f"an owner statement needs a label of 1..{MAX_LABEL} characters")
    return SourceIn(Source.OWNER_STATEMENT, None, label)


def require_confirmed(confirmed: bool) -> None:
    """Запись делается только после слова человека: агент сам ничего не «запоминает» в Wiki."""
    if confirmed is not True:
        raise NoteError("the person must confirm this before it is written")


def dedupe_key(kind: Kind, body: str, source: SourceIn) -> str:
    """Ключ по виду, нормализованному тексту и проверенному источнику."""
    return digest(kind, squash(body).casefold(), source.kind, source.event_id, source.event_fingerprint, source.label)
