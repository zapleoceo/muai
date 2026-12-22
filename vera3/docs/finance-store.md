# Хранилище Финансов (fin_*)

Часть F1 «Офиса с нуля» (T1 §8.1, §8.4, §10). Финансы переезжают из общей
JSON-таблицы `console_studio_items` (виды `finance`, `finance_balances`,
`finance_mono`, `finance_mono_month`, `finance_bybit`) в собственные таблицы.
Экран по умолчанию читает KV (`FINANCE_READ=kv`, см. «Переключатель чтения»); новые части (график F3, курсы F2,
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
- `fin_tx_links` — связь операции с событием Веры (F5, D3); привязку чеков ведёт `finance-receipts.md`.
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
перепроверяет расписание не реже раза в 15 минут. Синхронизация Mono и Bybit
в двух процессах сразу безопасна: резервирование заданий идёт под общей
блокировкой Студии. У Финансиста (F8) такой блокировки нет, его цикл должен
работать только в одном процессе, поэтому порядок ниже важен.

Службе нужны `VERA_FINANCE_SOURCES` (без неё поиск чека за период отвечает
«недоступно») и `OFFICE_ROOM` (комната вопросов Финансиста); Compose передаёт их
так же, как пульту.

История Bybit (`bybit_ledger`: сделки, журнал счёта, пополнения, выводы,
переводы, конвертации) читается только в службе; пульт в режиме `inproc` её
не трогает. Служба в compose под профилем `finance` и по выкатке не стартует.

Включение после наката 094/095 и сверки, из `vera3/infra`:

1. `docker compose --profile finance build finance` — собрать образ заранее.
2. В `.env` поставить `FINANCE_SYNC=service`, затем
   `docker compose up -d --no-deps dashboard`. Старый пульт завершён, новый не
   запускает циклы: `docker exec vera3-dashboard printenv FINANCE_SYNC` → `service`.
3. В `.env` добавить `finance` к текущему списку `COMPOSE_PROFILES`, например
   `COMPOSE_PROFILES=dispatcher,finance`. Заменять список нельзя: без `dispatcher`
   Compose перестанет обновлять и запускать диспетчера.
4. `docker compose up -d --no-deps finance`, проверить
   `docker compose ps dashboard dispatcher finance` и журнал `vera3-finance`.

Между шагами 2 и 4 синхронизация не идёт нигде, поэтому выполнять их подряд и без
выкатки между ними.

Откат в обратном порядке: сначала `docker compose --profile finance stop finance`,
затем в `.env` вернуть `FINANCE_SYNC=inproc` и убрать только `finance` из
`COMPOSE_PROFILES`, затем `docker compose up -d --no-deps dashboard`.

## Переключатель чтения `FINANCE_READ` (F1)

Адаптер `dashboard.console.studio_team.finance_read` стоит рядом с `studio_team.state` и
используется только для чтения вида `finance` (ручные записи) на страницах: список и итоги
(`api`), календарь (`calendar_api`), обзор (`overview`), остатки (`balances.read` для показа) и
предпросмотр разбора (`history_preview`). Запись и чтение перед записью (`edit`, `find` внутри `atomic`)
остаются на KV; хранилища `finance_mono`, `finance_mono_month`, `finance_bybit` тоже на KV.

| Значение | Что делает |
|---|---|
| `kv` (по умолчанию) | как раньше, таблицы не читаются |
| `shadow` | читает KV и таблицы, отдаёт KV, в журнал пульта пишет итог сверки (ниже) |
| `pg_fallback` | читает `fin_records`, если зеркало свежее; при отставании или любой ошибке отдаёт KV (в журнал — причина или тип ошибки) |

В `pg_fallback` таблицы читаются, только если зеркало совпадает с KV (сверка и чтение — один SQL-оператор, один снимок) (те же id и
документы, `repo.records_if_fresh()`); при любом расхождении (запись добавлена, изменена или удалена, а копия
отстала) и при ошибке читается KV, в журнал — `reason=mirror_stale`. Для одной записи сверяется только она
(`repo.record_if_fresh`). Документ берётся из `fin_records.kv` как он лежит в KV, в том же
порядке (`at` по убыванию, затем id). Для сверки в `shadow` без проверки свежести — `repo.records_all()` и
`repo.record_all(id)`.

Остатки (`finance_balances`) на таблицы НЕ переключены: в `fin_balances` нет полей документа
(`rev`, `excluded`, `colors`, `hidden`) и `ts`/`profile` точек Mono. Страницы
читают остатки из KV при любом значении флага.

Вывод `shadow` в журнале `vera3-dashboard`, без сумм, ключей и текста операций:

- расхождение — предупреждение сразу, при каждой такой сверке: `finance_read shadow store=finance kv=N pg=N
  differ=D` для списка или `key_differs=1` для одной записи; сбой таблиц — `pg_error=<тип>`;
- совпадение — `finance_read shadow ok checks=N` (INFO) при первой совпавшей сверке после запуска и дальше не
  чаще раза в час; `checks` — число совпавших сверок с прошлой такой строки. Сверка идёт только при чтении
  Финансов: пока страницы не открывают, строк нет. Отсутствие и предупреждений, и `ok` значит, что сверки не было.

KV и таблицы читаются двумя запросами, поэтому запись между ними может дать одиночное расхождение.

Включение: `FINANCE_READ=shadow` в `.env`, перезапуск пульта (`docker compose up -d dashboard`). Через сутки
`docker logs --since 24h vera3-dashboard 2>&1 | grep finance_read` показывает строки `ok` и ни одной с `differ`
или `pg_error` — затем `pg_fallback`.

Откат: `FINANCE_READ=kv` (или убрать переменную) и перезапуск пульта. Данные не меняются, запись
всё время шла в KV.

## Лента транзакций и разбор (F6)

Вкладка «Транзакции» в Финансах, за флагом `FINANCE_FEED=off|on` (по умолчанию `off`; неверное значение
показывается как `off`). Новых таблиц и миграций нет: лента читает `fin_postings`-типы из `fin_transactions`
личного контура (`scope.confirmed_refs`, как обзор и Входящие), статус и объяснение — колонки 094.
`FINANCE_FEED` передаётся в `dashboard` через Compose. `confirmed_refs` находит активный Bybit через
существующий профиль владельца. При снятии ключа операции этого профиля перестают отображаться, Mono доступен.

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
