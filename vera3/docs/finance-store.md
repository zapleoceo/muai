# Хранилище Финансов (fin_*)

Часть F1 «Офиса с нуля» (T1 §8.1, §8.4, §10). Финансы переезжают из общей
JSON-таблицы `console_studio_items` (виды `finance`, `finance_balances`,
`finance_mono`, `finance_mono_month`, `finance_bybit`) в собственные таблицы.
Экран пока читает KV, как раньше; новые части (график F3, курсы F2,
FinanceSource F4, понимание транзакций F5) читают таблицы через
`vera_shared.finance.repo`.

## Таблицы (миграция 094)

- `fin_accounts` — счёт. Ключ `external_hash` у Mono и Bybit — провайдер и
  область (`mono:<хеш счёта>`, `bybit:<хеш ключа>`, равен `provider_ref`):
  одноимённые счета и разные профили Bybit не сливаются. Ручные счета — как в
  KV, валюта + имя без учёта регистра (`name:<валюта>:<имя>`). Ряд остатков
  «Bybit» в KV один на все ключи, поэтому после смены профиля он переходит к
  счёту нового ключа; операции старого ключа остаются на его счёте.
  `owner` (`self`/`mother`) у Mono;
  `chart_selected`, `chart_color` — для графика F3.
- `fin_balances` — остаток на конец дня `(account_id, day)`; `amount NULL` —
  остаток дня неизвестен (как `null` в KV); `source` — `manual`, `mono`, `bybit`;
  `estimated`, `observed_at`.
- `fin_transactions` — операция со знаком (расход < 0), `op_type`:
  `statement` (выписка Mono), `card` (карта Bybit), `execution`,
  `transaction_log`, `deposit`, `withdrawal`, `transfer`, `convert`. `raw` —
  поля провайдера без адресов и тегов; `status`/`explanation`/`explained_by`/
  `confidence` заполняет F5. `kv_ref` — документ KV, из которого строка пришла
  (`NULL` — операция есть только в таблицах).
  Проводки (деньги счёта с внешним миром) — представление `fin_postings`:
  `statement`, `card`, `deposit`, `withdrawal`. Остальные типы — журналы
  биржи, повторяют те же деньги внутри Bybit; суммы считают только по
  `fin_postings`. Повторное обновление статуса события правит ту же строку
  (`external_hash` уникален).
- `fin_tx_links` — связь операции с событием Веры (F5, D3).
- `fin_records` — ручные записи (`finance`), колонки `ledger.Record`, полный
  документ в `kv`.
- `fin_sync_state` — по источнику, области и ручке: курсор `cursor_ms`,
  `last_attempt_at`, `last_ok_at`, код и текст ответа провайдера (`ret_code`,
  `ret_msg`, без ключей и подписей), `missing_permission`, число
  импортированных строк. У Mono и карты Bybit — копия документа состояния KV
  без шифра.

## Двойная запись (миграция 095)

Как у Входящих (091): триггеры `fin_mirror_ins`, `_upd`, `_del` на
`console_studio_items` копируют документы в той же транзакции, поэтому
пульт, синхронизация Mono и Bybit в любом процессе пишут в таблицы без
правок кода. Строки копии помнят документ: новая версия документа обновляет
строки на месте (id операций и связи не теряются) и удаляет лишние. Сбой
копии — WARNING в журнал Postgres, запись KV не откатывается.

- `finance_parity()` — сверка: число остатков, число (валюта, день), где
  число или сумма остатков разошлись, число операций Mono и карты Bybit, число
  ручных записей, а также `*_rows_differ` — строки остатков, операций Mono,
  карты Bybit и записей, которые расходятся по ключу, значениям или ключу
  счёта (должно быть 0). Из Python — `repo.parity()`.
- `finance_resync()` — переписать копию из KV и убрать строки удалённых
  документов.

Миграция переносит накопленное и падает, если сверка разошлась. Прогон на
копии прода 18.12: остатки 266/266, дней с расхождением 0, операции Mono
461/461, записи 1/1; повторный накат ничего не меняет.

Накат: `scripts/apply_migration.sh infra/migrations/094_finance_tables.sql`,
затем `095_finance_mirror.sql`. Откат двойной записи (данные не трогаются):
`DROP TRIGGER IF EXISTS fin_mirror_ins|_upd|_del ON console_studio_items`.

`finance_review`, `finance_undo`, расписания и снимок календаря остаются
служебными документами KV и не переносятся. Обязательства календаря (записи
`bill`/`payable`/`receivable` и снимок) переносит в таблицы 101 отдельный
перенос F7 — см. [finance-obligations.md](finance-obligations.md).

## Bybit: история счёта (T1 §8.4)

`dashboard.console.finance.bybit_ledger` читает только на чтение и пишет в
`fin_transactions`; разбор строк — `bybit_ops` (`execution`,
`transaction_log`, `deposit`, `withdrawal`, `transfer`, `convert`).

| Ручка | Окно | Листание |
|---|---|---|
| `/v5/execution/list` (spot, linear, inverse, option) | 7 дней | курсор |
| `/v5/account/transaction-log` (UNIFIED) | 7 дней | курсор |
| `/v5/asset/deposit/query-record` | 29 дней | курсор |
| `/v5/asset/withdraw/query-record` (все типы) | 29 дней | курсор |
| `/v5/asset/transfer/query-inter-transfer-list` | 7 дней | курсор |
| `/v5/asset/exchange/query-convert-history` | без времени | номер страницы |
| `/v5/asset/exchange/order-record` | без времени | курсор |

Описание ручек — `Endpoint`. История догружается окнами от
`FINANCE_BYBIT_BACKFILL_DAYS` (по умолчанию 365) до текущего момента, не больше
12 окон на ручку за проход; открытое окно перечитывается с перекрытием в час.
`sync()` проходит все ручки; по каждой в `fin_sync_state` — либо
импортированные строки и курсор, либо код отказа Bybit, а при 10005 — какое
право ключа нужно. Проход раз в 15 минут из `bybit_worker.loop` через
`ledger_tick()`, бюджет 240 с.

Клиент `bybit`: `reader()` открывает подписанный клиент; `query` логирует
`retCode`/`retMsg` каждой ручки при отказе (без ключа и подписи) и бросает
`BybitError`, при 10006 (лимит частоты) повторяет с паузой 2 и 4 с. История
карты (`/v5/card/transaction/query-asset-records`) — POST с параметрами в
JSON-теле: вариант «параметры в адресе + пустое тело» Bybit отклонял кодом
120110001 `param_illegal`. Три вида истории карты читаются по очереди, а не
параллельно: параллельные запросы получали 10006. Коды отказов (`refusals`,
без текста провайдера) попадают в отчёт `finance_bybit` и через зеркало — в
`fin_sync_state` (ручка `card`).

## Репозиторий `vera_shared.finance.repo`

- `bybit_account(scope)` — счёт «Bybit» (USD) для ключа.
- `upsert_operations(account_id, operations)` — идемпотентно записать
  `Operation` по `external_hash`.
- `sync_cursor(source, scope, endpoint)`, `record_sync(source, scope, endpoint,
  SyncResult)` — курсор и результат прохода ручки.
- `sync_report(source)` — состояние всех ручек источника.
- `parity()` — сверка KV и таблиц.
- `account_refs()` — имя счёта → `provider_ref` (личный контур переноса F7).

## Служба vera3-finance

`python -m dashboard.console.finance.service` — циклы Mono и Bybit вне
процесса пульта (тот же образ, те же переменные и роль БД). Пульт запускает
циклы у себя, пока `FINANCE_SYNC=inproc` (по умолчанию); при
`FINANCE_SYNC=service` — только служба (`runs_in_console()`). Здоровье службы —
файл-пульс `FINANCE_HEARTBEAT` (по умолчанию `/tmp/finance-alive`), обновляется
раз в минуту. Подключение ключа в пульте не будит службу: цикл Bybit сам
перепроверяет расписание не реже раза в 15 минут. Оба процесса одновременно
безопасны: резервирование заданий идёт под общей блокировкой Студии.

История Bybit (`bybit_ledger`: сделки, журнал счёта, пополнения, выводы,
переводы, конвертации) читается только в службе; пульт в режиме `inproc` её
не трогает. Служба в compose под профилем `finance` и по выкатке не стартует:
включение после наката 094/095 и сверки — `COMPOSE_PROFILES=finance` и
`FINANCE_SYNC=service` в `.env`, затем `docker compose up -d`.

## Лента транзакций и разбор (F6)

Вкладка «Транзакции» в Финансах, за флагом `FINANCE_FEED=off|on` (по умолчанию `off`; неверное значение
показывается как `off`). Новых таблиц и миграций нет: лента читает `fin_postings`-типы из `fin_transactions`
личного контура (`scope.confirmed_refs`, как обзор и Входящие), статус и объяснение — колонки 094.

- `GET /console/api/finance/feed/state` — `{enabled, review, presets}`; вкладка появляется только при `enabled`.
- `GET /console/api/finance/feed?account=&sign=in|out&status=explained|unknown|pending&before=&limit=` —
  страница, новые сверху, курсор `before` из `next`. `unknown` — вся очередь разбора (`unknown` и `needs_owner`),
  `pending` — ещё не разбиралась (`status IS NULL`).
- `POST /console/api/finance/feed/{id}/classify {explanation}` — «Разобрать» и готовый ответ для одной записи:
  `status=explained`, `explained_by=owner`, `confidence=1`. Личный контур и статус `unknown|needs_owner` проверяет
  сам UPDATE в той же транзакции: уже разобранная запись — 409 (`feed.AlreadyDecided`), ничего не меняется;
  вне контура — 404. Пакетный разбор «похожих» вернётся отдельным PR по идентификатору контрагента с
  зафиксированными проверенными id, а не по имени и знаку.

Связь с F5 тонкая: F6 только читает и пишет колонки `status/explanation/explained_by/confidence`. Когда F5 хранит
правила владельца (`fin_explanations`), пакет «для похожих» можно строить на `explain_rules.owner_rule`.

Код: `vera_shared.finance.feed` (`page`, `review_count`, `classify`, исключение `NotFound` — операции нет или она вне
контура) и `dashboard.console.finance.feed_api` (`get_feed`, тело запроса `Classify`).
