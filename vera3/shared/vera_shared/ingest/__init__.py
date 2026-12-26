"""Ядро ингестора: то, что у каждого источника одинаково.

Источник приносит своё — транспорт к API, курсор, разбор полезной нагрузки в
спецификацию события. Всё остальное берёт отсюда, а не переписывает заново:

| Модуль | Что даёт |
|---|---|
| `writer` | единственная запись в `events` для всех источников: `insert_events()` (пачка), `add_event()` / `write_event()` / `write_event_once()` (одно событие), `event_values()` (NUL, длина, пустой текст, начальный статус) |
| `authors` | `sync_author_entities()` — автор события → person-сущность |
| `loop` | `poll_forever()` — цикл, который не падает без ключа |
| `authorship` | `resolve_author()` — таблица «источник → автор» для графа |

Порядок добавления источника — docs/sources.md, «Adding a new source».
"""
from vera_shared.ingest.authors import AuthorExtractor, sync_author_entities
from vera_shared.ingest.authorship import (
    AUTHOR_RESOLVERS,
    OWNER,
    Author,
    resolve_author,
)
from vera_shared.ingest.loop import AUTH_RETRY_S, poll_forever
from vera_shared.ingest.writer import (
    START_STATUSES,
    add_event,
    clean_text,
    event_values,
    insert_events,
    valid_spec,
    write_event,
    write_event_once,
)

__all__ = [
    "AUTHOR_RESOLVERS",
    "AUTH_RETRY_S",
    "OWNER",
    "START_STATUSES",
    "Author",
    "AuthorExtractor",
    "add_event",
    "clean_text",
    "event_values",
    "insert_events",
    "poll_forever",
    "resolve_author",
    "sync_author_entities",
    "valid_spec",
    "write_event",
    "write_event_once",
]
