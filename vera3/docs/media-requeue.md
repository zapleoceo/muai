# Уход за очередью медиа: устройство модулей

Что делает проход (уборка, пересмотр, доливка, замер), кто и когда его запускает, описано в
[`media-worker.md`](./media-worker.md). Здесь — где какой шаг лежит в коде.

С 26.12.2026 (Пульт, этап 8) бывший `vera_shared/media_requeue.py` на 326 строк разделён по
обязанностям. Поведение не менялось: SQL, порядок шагов, размер очереди
(`VERA_MEDIA_QUEUE_TARGET`, по умолчанию 800), срок `EVERY` (3 часа), замок `REQUEUE_LOCK_KEY`,
ключи `app_control` (`media_requeue_at`, `media_backlog_total`, `media_backlog_left`) и режим
`dry_run` те же.

| Модуль `vera_shared/` | Обязанность | Что в нём |
|---|---|---|
| `media_requeue.py` | запуск по сроку | `run`, `_due`, `_steps`, `REQUEUE_LOCK_KEY`, `LAST_RUN_KEY`, `EVERY` |
| `media_requeue_rows.py` | чтение и смена пометок | `_rows`, `_retag`, `SCAN_S` (срок запроса 300 с) |
| `media_requeue_review.py` | разбор политикой и пересмотр | `_verdicts`, `sweep` (шаг 1), `revisit` (шаг 2) |
| `media_requeue_top_up.py` | долив очереди | `top_up` (шаг 3), `TARGET` |
| `media_requeue_measure.py` | замер остатка | `measure` (шаг 4), `BACKLOG_TOTAL_KEY`, `BACKLOG_LEFT_KEY` |

Импорты идут в одну сторону: `media_requeue` → `review`, `top_up`, `measure` → `rows`
(`top_up` берёт ещё `_verdicts` из `review`). Соседи вызываются через модуль
(`media_requeue_rows._rows(...)`), а не копией имени, поэтому подмена в тесте попадает туда, где функция
живёт: сессию подменяют в `media_requeue_rows`, `TARGET` — в `media_requeue_top_up`, а `_steps`,
`utc_naive_now` и `try_advisory_lock` — в `media_requeue`.

Вызовы снаружи не менялись: media-worker и `scripts/media_requeue.py` зовут `media_requeue.run`.

Набор функций, их параметры, ключи, сроки и граф импортов держит
`tests/unit/test_media_requeue_split.py`. Поведение шагов проверяют `tests/unit/test_media_requeue.py`
и `tests/integration/test_media_release_pg.py` (Postgres).
