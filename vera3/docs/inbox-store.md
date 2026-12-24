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
  `personal` (миграция 124) закрывает входящее от обычных агентов, см.
  [отметку «личное»](agent-room.md).
- `inbox_attempts` — обращения к шагам очереди Брокера (`queue`, `step`,
  `provider`, `model`, `ms`, `outcome`, `error_kind`). ORM: `InboxAttemptRow`.
- Переходные `kv_receipt` / `kv_job` — копия документов KV (у задания без
  поля `due`). Нужны, пока экран читает решение в старом формате; снимаются
  вместе со старым путём записи.

## Двойная запись (миграция 091)

Документы `inbox_job` / `inbox_receipt` пишут семь мест (быстрый разбор,
профильный разбор, прямые поручения из пульта, CI-почта, SQL-триггер 087,
аренды `jobs.*`). Поэтому копия делается триггерами `inbox_items_mirror_ins`,
`_upd`, `_del` на `console_studio_items`: в той же транзакции, что и
документ, и ни один писатель KV её не обходит. Удаление документа и смена
его `kind`/`id` очищают старую копию (`inbox_items_forget`); строка
остаётся, потому что у неё могут быть шаги и попытки нового диспетчера.
Производные колонки считает `inbox_items_derive` из обоих документов сразу
(решение важнее состояния задания).

Старые документы бывают любой формы, поэтому числа и времена разбираются
безопасно (`inbox_int`, `inbox_ts`, не-объект JSON — «нет полей»), а любой
сбой копии — WARNING в журнал Postgres, без отката записи KV. Пропуск
находит сверка `parity()`, чинит `SELECT inbox_items_resync()` (возвращает
число исправленных документов; 0 — копия точная).

Миграция переносит накопленные документы через `inbox_items_resync()` и
падает, если ключи или содержимое KV и копий разошлись. Накат на копии прода
18.12: 1974 квитанции, 4627 заданий, 5584 строки, 2,5 с; повторный накат и
повторный `inbox_items_resync()` ничего не меняют.

Накат: `scripts/apply_migration.sh infra/migrations/090_inbox_items.sql`, затем
`091_inbox_items_mirror.sql`.

Откат двойной записи (данные не трогаются): `DROP TRIGGER IF EXISTS
inbox_items_mirror_ins|_upd|_del ON console_studio_items` и `INBOX_STORE=kv`.
Включение обратно — повторный накат 091 (он же досинхронизирует копию).

## Чтение экрана: флаг `INBOX_STORE`

По умолчанию источник следует за `INBOX_TRIAGE` ([server-dispatcher.md](server-dispatcher.md)):
`one` читает `tables`, `legacy` читает `kv`. Явный `INBOX_STORE=kv` или
`tables` важнее. Переключает только источник
чтения в `dashboard/console/inbox/repo.py` через `console/inbox/store.py`:
`mode()`, `receipt_join()` (решение по событию, `ReceiptJoin`),
`job_holds_event()` (выборка для быстрого разбора), `direct_receipts()`
(квитанции прямых поручений `studio-…`). Запись в обоих режимах идёт в KV,
копию делает триггер, поэтому ответ `/console/api/inbox` в обоих режимах
одинаков (тесты `test_inbox_store.py`, `test_inbox_items_pg.py`). Порядок
включения по T1 §10: двойная запись → сравнение сутки → `tables` → неделя →
снятие KV отдельной карточкой.

При едином разборе истина одна: `inbox_items`. `store.confirm()` проверяет, что
решение попало в строку входящего, иначе `MirrorGap` откатывает всю
транзакцию и задание повторяется. Документ KV остаётся копией для отката на неделю.

**Сверка.** `parity.mismatches()` одним запросом сравнивает оба хранилища, `mirror.compare()`
раз в 10 минут пишет в журнал пульта `inbox parity: N mismatches` и ключи
нескольких документов, без содержимого. Последний итог:

```sql
SELECT body FROM console_studio_items WHERE kind='inbox' AND id='parity';
```

Ожидается 0. Если не 0, `SELECT inbox_items_resync();` приводит `inbox_items` к документам KV.

## Репозиторий `vera_shared.inbox`

- `repo.admit(candidate)` — идемпотентно завести элемент по `InboxCandidate`.
- `repo.get(source_kind, source_ref)`, `repo.recent(limit, statuses)` —
  `InboxItem`; `recent` — первая страница ленты, новые сверху.
- `repo.changes(after, limit)` — поток изменений для живой ленты (K4) по
  курсору `(updated_at, id)`: страница после курсора плюс окно `LATE_COMMIT`
  (5 с) до него, чтобы не потерять запись, закоммиченную позже соседней.
  Доставка «хотя бы раз»: потребитель обновляет элемент по `id`. Курсор
  сдвигается только по странице, поэтому пачка больше `limit` дочитывается,
  а старое входящее, изменённое позже, приходит снова.
- `repo.after(after_id, since=…, limit)` — только чтение: новые элементы по
  возрастанию `id`, полученные не раньше `since`. Им читает тень Сервер-диспетчера
  (`docs/server-dispatcher.md`).
- `repo.add_step(item_id, step, state, ms)` — шаг разбора в `steps`.
- `attempts.add_attempt(...)`, `attempts.attempts(item_id)` — журнал
  обращений к очереди; номер выдаётся под блокировкой строки входящего, так
  что параллельные шаги не сталкиваются.
- `parity.parity()` — сверка двойной записи по каждому виду: документов KV,
  копий, точных совпадений, расхождений содержимого, пропусков и лишних
  копий (`ref_kind()` — как ключ KV ложится на `source_kind`).

## Порт источников `InboxSource`

`vera_shared.inbox.contracts.InboxSource`: `pull(after_cursor, limit)` →
список `InboxCandidate` с `cursor` для следующего вызова. Реализация
`vera_shared.inbox.sources.EventsSource` читает все коннекторы Веры из
`events` (курсор — `events.id`, скрытые события пропускаются, `thread_key()`
собирает ключ диалога из `chat_id` / `thread_id` / `meeting_id` /
`session_id`). `FinanceSource` (F4) и `SystemSource` добавятся отдельными
реализациями; диспетчер от них не зависит.

## FinanceSource (F4)
`vera_shared.inbox.finance_source.FinanceSource(refs)` — порт `InboxSource` для Финансов: новые проводки (`statement`, `card`,
`deposit`, `withdrawal`) за двое суток по счетам личного контура. Контур один с обзором Финансов:
`vera_shared.finance.scope.confirmed_refs` — Mono из документа `finance_mono/self` и подключений, отмеченных своими (`finance.scope.is_own`), и Bybit только для текущего ключа
(`bybit:<область>`), отбор по `fin_accounts.provider_ref`; `dashboard.console.finance.scope.confirmed_refs` подставляет
текущий ключ. Нет ключа — нет Bybit. `finance_intake.run_once(source)` кладёт операции в `inbox_items`
(`source_kind=transaction`, `source_ref`=`fin_transactions.id`, `tx_id`; сумма, описание и счёт не копируются) через `admit`:
общий с диспетчером `routing.TRANSACTION_RULE` ставит `to_finance` в той же транзакции PostgreSQL вместе с квитанцией разбора.
Время решения измеряется от получения по общей цели `inbox.sla.DECISION_SLA_MS`.
Операция ждёт Финансиста без создания поручения и без вызова модели. `FinanceSource.pending` восстанавливает прежнюю
неразобранную операцию только в действующем личном контуре. Новая операция, сохранённая позже большей по ID,
попадёт во Входящие в пределах двухдневного окна. Повтор сохраняет прежнее решение.
Финансовые таблицы не пишутся. Воркер
`console/inbox/finance_worker.py` раз в минуту, только при `FINANCE_INBOX=on` (по умолчанию `off`; на показе неверное
значение = `off`). Лента показывает строки `tx:<id>` (источник `finance`, плитка «Финансы») с действием «Транзакция»;
текст читается из Финансов при показе (`finance_source.visible`): снят счёт из контура или ключ — строка пропадает.
Строки идут в общую страницу вместе с сообщениями, курсор считается по всем. Откат: `FINANCE_INBOX=off` и
`finance_intake.rollback()` (удаляет только `source_kind=transaction`). В журнал идёт только число операций.
Функция репозитория: `inbox.repo.forget_kind` (откат источника).
Тесты: `tests/unit/test_inbox_finance.py` и параллельный приём в `tests/integration/test_finance_tables_pg.py`.
Функции контура: `finance.scope.mono_docs` (документы `finance_mono` для подсчёта ссылок), `finance.scope.confirmed_refs`.
