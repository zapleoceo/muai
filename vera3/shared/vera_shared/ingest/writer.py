"""Единственное место записи события в `events` — для всех источников.

Раньше в events писали шесть мест, каждое по-своему: шлюз (`/event/{source}`,
голосовая сессия, сессия Claude), пакетный ингестор, память и голосовые
поручения. NUL чистил только один из них, длину резал каждый сам или никто,
пустой текст решался по-разному. Теперь все шесть вызывают этот модуль:

- `event_values` — одно правило подготовки строки: NUL и одиночные суррогаты
  убираются из текста, метаданных, account и любых jsonb-полей; content_text
  и transcript_text режутся по потолкам `text_chunks` (content_text с блоками
  вложений Gmail — до 73 000 вместе, тело до них — по общему потолку), короткие
  строковые колонки — по своей длине; пустой текст всегда "" (`clean_text`);
  начальный статус — только из `START_STATUSES`; `metadata` принимается как
  `metadata_`.
- `add_event` — одна строка в сессии вызывающего (память и поручения пишут в
  своей транзакции); `write_event` — то же в своей сессии; `write_event_once` —
  то же, но при повторе отдаёт id уже существующей строки.
- `insert_events` — пачка одним многострочным INSERT (ингесторы). Лишнее поле
  и неизвестный статус событие не теряют: поле отбрасывается, статус
  становится pending, оба — с записью ERROR.

Дедуп везде один: `ON CONFLICT (source, source_event_id)`, атомарный при
параллельных писателях. Раньше часть ингесторов делала check-then-insert, и
у gmail (scripts/gmail_backfill.py параллельно поллеру) вместо безобидного
дубля выходил IntegrityError и потеря всей пачки.

Спецификация события — kwargs `EventRow` (имена атрибутов: `metadata_`;
`metadata` переводится в `metadata_`). Обязательны source, source_event_id и
occurred_at.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any

from sqlalchemy import ColumnElement, String, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from vera_shared.attachment_text import ATTACHMENT_OPEN, MAX_ATTACHMENT_CHARS
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.events.visibility import HIDDEN_STATUS
from vera_shared.text_chunks import MAX_CONTENT_CHARS, MAX_TRANSCRIPT_CHARS

log = logging.getLogger(__name__)

REQUIRED_FIELDS = ("source", "source_event_id", "occurred_at")
#: Ключ дедупа. Его не режем и не чистим сверх NUL: обрезанный ключ склеил бы
#: два разных события в одно.
DEDUP_KEY = ("source", "source_event_id")
#: С чем событие может родиться — статусы events (docs/domain-model.md).
#: Обычный старт — pending (в триаж) и media_pending (сначала распознавание фото
#: и голоса, ингестор telegram); память пишет hidden (факт агента ждёт
#: владельца) и superseded (похожая запись занята воркером). Остальные —
#: для засева и переноса уже разобранных событий. Строка вне списка — опечатка:
#: такое событие не увидел бы ни один воркер.
START_STATUSES = ("pending", "media_pending", HIDDEN_STATUS, "superseded",
                  "processing", "done", "error", "dead")
#: Потолки длинных текстов. Короткие строковые колонки режутся по своей длине.
TEXT_LIMITS = {"content_text": MAX_CONTENT_CHARS, "transcript_text": MAX_TRANSCRIPT_CHARS}

_COLUMNS = {attr.key: attr.columns[0] for attr in EventRow.__mapper__.column_attrs}
_STRING_LIMITS = {
    key: column.type.length for key, column in _COLUMNS.items()
    if isinstance(column.type, String) and column.type.length and key not in DEDUP_KEY
}


def _insert_for(session: Any):
    """ON CONFLICT есть в обоих диалектах, но в разных модулях.

    Прод — Postgres; SQLite нужен, чтобы дедуп проверялся настоящей базой в
    тестах, а не моком — как JsonType и BigIntPk в db/models.py.
    """
    bind = getattr(session, "bind", None)
    dialect = getattr(getattr(bind, "dialect", None), "name", "postgresql")
    return sqlite_insert if dialect == "sqlite" else pg_insert


def storable(value: Any) -> Any:
    """Без NUL и одиночных суррогатов: Postgres отвергает из-за них всю пачку."""
    if isinstance(value, str):
        return value.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, dict):
        return {storable(key): storable(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [storable(item) for item in value]
    return value


def clean_text(value: str | None, limit: int | None = MAX_CONTENT_CHARS) -> str:
    """Текст события по одному правилу для всех источников.

    Пустой текст — не ошибка: у медиа без подписи или реакции текста нет, а
    колонка NOT NULL. Поэтому None, пустая строка и строка из одних пробелов
    становятся "", событие пишется. Непустой текст не обрезается по краям:
    отступы и переносы — часть сообщения, а `RawEvent` и память чистят края
    сами до записи. `limit=None` — без обрезки."""
    text = storable(value or "")
    if not text.strip():
        return ""
    return text[:limit]


def _clip_content(text: str) -> str:
    """Потолок content_text, не задевающий вложения.

    Gmail режет тело письма сам и дописывает после него текст вложений
    (`ingestor_gmail.attachments.apply_blocks`), а сумма счёта часто только во
    вложении (`money.facts`). Поэтому до первого блока `--- attachment:` текст
    режется по `MAX_CONTENT_CHARS`, а от него до конца — по `MAX_ATTACHMENT_CHARS`
    плюс то, что тело не заняло: вместе не больше 73 000. Строка-маркер бывает и в
    самом теле письма; остаток тела после неё не должен вытеснить вложение."""
    start = text.find(ATTACHMENT_OPEN)
    if start == -1:
        return text[:MAX_CONTENT_CHARS]
    body = text[:start][:MAX_CONTENT_CHARS]
    return body + text[start:][:MAX_ATTACHMENT_CHARS + MAX_CONTENT_CHARS - len(body)]


def valid_spec(spec: dict[str, Any]) -> bool:
    missing = [key for key in REQUIRED_FIELDS if not spec.get(key)]
    if missing:
        log.error("событие без %s — отброшено (source=%r)",
                  ", ".join(missing), spec.get("source"))
        return False
    return True


def _renamed(spec: dict[str, Any]) -> dict[str, Any]:
    """`metadata` — имя колонки и поля `RawEvent`; атрибут модели — `metadata_`."""
    if "metadata" not in spec:
        return spec
    if "metadata_" in spec:
        raise ValueError("у события и metadata, и metadata_")
    spec = dict(spec)
    spec["metadata_"] = spec.pop("metadata")
    return spec


def _salvage(spec: dict[str, Any]) -> dict[str, Any]:
    """Пачка не теряет событие из-за лишнего поля или опечатки в статусе.

    Лишний ключ отбрасывается, неизвестный статус становится pending — оба с
    записью ERROR (только источник и имена, без значений: в ключе gmail адрес
    ящика). Событие пишется: триаж его увидит, а лог покажет, чей код чинить."""
    spec = dict(spec)
    if "metadata" in spec and "metadata_" in spec:
        spec.pop("metadata")
        log.error("%s: у события и metadata, и metadata_ — взято metadata_",
                  spec.get("source"))
    spec = _renamed(spec)
    unknown = sorted(set(spec) - set(_COLUMNS))
    if unknown:
        log.error("%s: у events нет полей %s — отброшены, событие пишется",
                  spec.get("source"), unknown)
        for key in unknown:
            del spec[key]
    status = spec.get("triage_status")
    if status and status not in START_STATUSES:
        log.error("%s: статус %r не стартовый — событие пишется как pending",
                  spec.get("source"), status)
        spec["triage_status"] = "pending"
    return spec


def event_values(spec: dict[str, Any]) -> dict[str, Any]:
    """Строка для INSERT по единому правилу. ValueError — спецификацию писать нельзя."""
    spec = _renamed(spec)
    unknown = sorted(set(spec) - set(_COLUMNS))
    if unknown:
        raise ValueError(f"у events нет полей {unknown}")
    missing = [key for key in REQUIRED_FIELDS if not spec.get(key)]
    if missing:
        raise ValueError(f"событие без {', '.join(missing)} (source={spec.get('source')!r})")
    status = spec.get("triage_status") or "pending"
    if status not in START_STATUSES:
        raise ValueError(f"событие не может родиться в статусе {status!r}")
    row = storable({**spec, "triage_status": status})
    row["content_text"] = _clip_content(clean_text(row.get("content_text"), limit=None))
    if row.get("transcript_text") is not None:
        row["transcript_text"] = row["transcript_text"][:TEXT_LIMITS["transcript_text"]]
    for key, length in _STRING_LIMITS.items():
        if isinstance(row.get(key), str):
            row[key] = row[key][:length]
    return row


def _statement(session: Any, row: dict[str, Any], update: Iterable[str] | None,
               where: ColumnElement[bool] | None) -> Any:
    stmt = _insert_for(session)(EventRow).values(**row)
    if update is None:
        stmt = stmt.on_conflict_do_nothing(index_elements=list(DEDUP_KEY))
    else:
        # Ключи set_ — ключи колонок: атрибут `metadata_` живёт в колонке metadata.
        set_ = {_COLUMNS[key].key: row[key] for key in update}
        stmt = stmt.on_conflict_do_update(index_elements=list(DEDUP_KEY),
                                          set_=set_, where=where)
    return stmt.returning(EventRow.id)


async def add_event(session: Any, spec: dict[str, Any], *,
                    update: Iterable[str] | None = None,
                    where: ColumnElement[bool] | None = None) -> int | None:
    """Одно событие в сессии вызывающего. → id новой строки, None — повтор.

    `update` — какие поля спецификации переписать у уже существующей строки
    (сессия Claude обновляет свою выжимку), `where` — при каком условии.
    Без `update` повтор ничего не меняет."""
    stmt = _statement(session, event_values(spec), update, where)
    return (await session.execute(stmt)).scalar_one_or_none()


async def write_event(spec: dict[str, Any], *,
                      update: Iterable[str] | None = None,
                      where: ColumnElement[bool] | None = None) -> int | None:
    """`add_event` в своей сессии и транзакции."""
    async with get_session() as s:
        return await add_event(s, spec, update=update, where=where)


async def write_event_once(spec: dict[str, Any]) -> tuple[int | None, bool]:
    """(id события, был ли это повтор). При повторе — id уже существующей строки."""
    async with get_session() as s:
        event_id = await add_event(s, spec)
        if event_id is not None:
            return event_id, False
        existing = await s.execute(
            select(EventRow.id).where(
                EventRow.source == storable(spec["source"]),
                EventRow.source_event_id == storable(spec["source_event_id"]),
            )
        )
        return existing.scalar_one_or_none(), True


def _usable(specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    usable = []
    for spec in specs:
        if not valid_spec(spec):
            continue
        try:
            usable.append(event_values(_salvage(spec)))
        except ValueError as exc:
            log.error("событие отброшено: %s", exc)
    return usable


async def insert_events(specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Вставить события, вернуть только реально вставленные (с `event_id`).

    Повтор уже виденного `(source, source_event_id)` молча пропускается — это
    и есть дедуп, и он безопасен при параллельных писателях. Лишнее поле и
    неизвестный статус событие не теряют (`_salvage`). С записью в лог
    отбрасывается только то, что записать нельзя: событие без source,
    source_event_id или occurred_at. Пачку кривая спецификация не роняет.

    Вставка идёт ПАЧКОЙ: один многострочный INSERT вместо round-trip на
    событие. Поллер gmail тянет до MAX_PER_RUN=500 писем за прогон, то есть
    раньше это были 500 отдельных обращений к базе внутри одной транзакции.
    """
    usable = _usable(specs)
    if not usable:
        return []

    async with get_session() as s:
        insert = _insert_for(s)
        # Многострочный VALUES требует одинакового набора колонок, а источники
        # заполняют разные поля. Не подставляем недостающие как NULL — это
        # затёрло бы server-side дефолты; вместо этого группируем по форме.
        # У одного источника форма обычно одна, так что групп почти всегда 1.
        by_shape: dict[frozenset[str], list[dict[str, Any]]] = {}
        for row in usable:
            by_shape.setdefault(frozenset(row), []).append(row)

        new_ids: dict[tuple[str, str], int] = {}
        for group in by_shape.values():
            stmt = (
                insert(EventRow)
                .values(group)
                .on_conflict_do_nothing(index_elements=list(DEDUP_KEY))
                # id недостаточно: RETURNING отдаёт только вставленные строки и
                # НЕ говорит, какой из specs какой. Ключ дедупа — он же ключ
                # сопоставления.
                .returning(EventRow.id, EventRow.source, EventRow.source_event_id)
            )
            for row in (await s.execute(stmt)).all():
                new_ids[(row.source, row.source_event_id)] = row.id

    # Порядок входа сохраняем: вызывающие ходят по результату как по своей пачке
    fresh = [
        {**row, "event_id": new_ids[key]}
        for row in usable
        if (key := (row["source"], row["source_event_id"])) in new_ids
    ]
    if fresh:
        log.info("%s: %d новых событий", fresh[0]["source"], len(fresh))
    return fresh
