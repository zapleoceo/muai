# Хранилище Входящих (inbox_items)

Часть I1 «Офиса с нуля» (T1 §4.1–4.2, §10). Входящие переезжают из общей
JSON-таблицы `console_studio_items` (виды `inbox_job` и `inbox_receipt`) в
собственные таблицы. Экран и разбор пока работают как раньше; новые части
(Сервер-диспетчер D1, экран I2, лента дашборда K4, FinanceSource F4,
«Агенты» A3) читают и пишут только через `vera_shared.inbox.repo`.

## Таблицы (миграция 090)

- `inbox_items` — одно входящее: `source_kind` (`event` | `transaction` |
  `system`) + `source_ref` (уникальная пара), источник, аккаунт, времена,
  `kind`, `status` (`new` | `deciding` | `decided` | `closed`), `reaction`
  (`assign`, `reply_needed`, `no_action`, `spam`, `expected`,
  `security_alert`, `to_finance`, `needs_owner`), решение старого формата
  `decision`, `reason`, `task_id`, `decided_at`, `decided_by`, `decision_ms`,
  `sla_state`, состояние задания разбора `job_state`, шаги `steps` (для живой
  ленты K4, последние 20). Текст сообщения не хранится — только `summary`
  (до 300 символов) и ссылка на источник. ORM: `InboxItemRow`.
- `inbox_attempts` — обращения к шагам очереди Брокера (`queue`, `step`,
  `provider`, `model`, `ms`, `outcome`, `error_kind`). ORM: `InboxAttemptRow`.
- Переходные `kv_receipt` / `kv_job` — копия документов KV (у задания без
  поля `due`). Нужны, пока экран читает решение в старом формате; снимаются
  вместе со старым путём записи.

## Двойная запись (миграция 091)

Документы `inbox_job` / `inbox_receipt` пишут семь мест (быстрый разбор,
профильный разбор, прямые поручения из пульта, CI-почта, SQL-триггер 087,
аренды `jobs.*`). Поэтому копия делается триггером `inbox_items_mirror` на
`console_studio_items`: в той же транзакции, что и документ, и ни один
писатель KV её не обходит. Производные колонки считает
`inbox_items_derive` из обоих документов сразу (решение важнее состояния
задания). Миграция тут же переносит накопленные документы и падает, если
счётчики KV и копий не совпали. Накат на копии прода 18.12: 1974 квитанции,
4627 заданий, 5584 строки, 1,4 с; повторный накат ничего не меняет.

Накат: `scripts/apply_migration.sh infra/migrations/090_inbox_items.sql`, затем
`091_inbox_items_mirror.sql`.

## Чтение экрана: флаг `INBOX_STORE`

`INBOX_STORE=kv` (по умолчанию) или `tables`. Переключает только источник
чтения в `dashboard/console/inbox/repo.py` через `console/inbox/store.py`:
`mode()`, `receipt_join()` (решение по событию, `ReceiptJoin`),
`job_holds_event()` (выборка для быстрого разбора), `direct_receipts()`
(квитанции прямых поручений `studio-…`). Запись в обоих режимах идёт в KV,
копию делает триггер, поэтому ответ `/console/api/inbox` в обоих режимах
одинаков (тесты `test_inbox_store.py`, `test_inbox_items_pg.py`). Порядок
включения по T1 §10: двойная запись → сравнение сутки → `tables` → неделя →
снятие KV отдельной карточкой.

## Репозиторий `vera_shared.inbox.repo`

- `admit(candidate)` — идемпотентно завести элемент по `InboxCandidate`.
- `get(source_kind, source_ref)`, `recent(limit, changed_after, statuses)` —
  `InboxItem`; `changed_after` по `updated_at` для живой ленты.
- `add_step(item_id, step, state, ms)` — шаг разбора в `steps`.
- `add_attempt(...)`, `attempts(item_id)` — журнал обращений к очереди.
- `parity()` — сверка двойной записи: число документов KV, копий и
  совпавших ключей по каждому виду.

## Порт источников `InboxSource`

`vera_shared.inbox.contracts.InboxSource`: `pull(after_cursor, limit)` →
список `InboxCandidate` с `cursor` для следующего вызова. Реализация
`vera_shared.inbox.sources.EventsSource` читает все коннекторы Веры из
`events` (курсор — `events.id`, скрытые события пропускаются, `thread_key()`
собирает ключ диалога из `chat_id` / `thread_id` / `meeting_id` /
`session_id`). `FinanceSource` (F4) и `SystemSource` добавятся отдельными
реализациями; диспетчер от них не зависит.
