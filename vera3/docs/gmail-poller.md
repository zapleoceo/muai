# Приём почты Gmail: раскладка кода

Служба `vera3-ingestor-gmail`. Что и как забирается из Gmail — в
[sources.md](./sources.md), раздел gmail. Здесь — где какой код лежит.

Пульт, этап 8 (26.12.2026): прежний `poller.py` (374 строки) разделён по
обязанностям. Функции перенесены целиком, поведение прежнее: те же запросы к
Gmail и их порядок, курсор history сохраняется там же и тогда же, те же
повторы, паузы и сроки, те же события и тексты журнала (логгер `gmail`).
Состояние ящика — один `Mailbox` на аккаунт, как и раньше.

| Модуль (`services/ingestor-gmail/src/ingestor_gmail/`) | Обязанность |
|---|---|
| `poller.py` | Точка входа образа (`python -m ingestor_gmail.poller`): `schedule` — по задаче на ящик, `start_hub_server` — внутренний `/hub/{op}` на :8000, `main_loop` — цикл раз в `GMAIL_POLL_S` |
| `mailbox_poll.py` | `poll_account` — один опрос ящика: доступ, прогон, сохранение курсора (`mark_account_polled`), статус (`mark_account_failed`), пауза после сбоя (`_retry_delay`, Retry-After); `POLL_S` |
| `mailbox_sync.py` | `Sync` — один прогон: история (`history_pages`) или полный листинг (`list_pages`) от снимка `snapshot_id`, письма по одному, вложения, карантин письма; `MAX_PER_RUN` |
| `mailbox.py` | `Mailbox` — состояние ящика в памяти; кэш OAuth-доступа `_access_token` |
| `gmail_cursor.py` | `build_query` — окно листинга с отступом `CURSOR_OVERLAP`; `filter_new_ids` — дедуп по БД |

Рядом, без изменений: транспорт `gmail_api.py`, разбор `message_parse.py`, SQL
`gmail_store.py`, карантин `quarantine.py`, вложения `attachments.py`.

Импорты идут в одну сторону: `poller` → `mailbox_poll` → `mailbox_sync` →
`mailbox`, `gmail_cursor`. Модуль `poller` никто не импортирует, и он не
реэкспортирует чужие имена: берите их из модуля, где они определены. Подмена
в тесте делается в модуле, который имя читает: например
`mailbox_sync.insert_events`, `mailbox.refresh_access`,
`mailbox_sync.MAX_PER_RUN`; для расписания — `poller.poll_account`.

Проверка раскладки — `tests/unit/test_gmail_poller_split.py`: прежний набор
функций, классов, методов и параметров, каждое имя в одном модуле, не больше
200 строк в модуле, нет круговых импортов, подменяемые имена читаются там, где
их подменяют, модули лежат в пакете, который копирует `Dockerfile` службы.
