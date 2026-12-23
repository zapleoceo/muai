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

## Описание и контрагент Mono (миграция 122)

`mono.texts` сохраняет в операции месяца поля банка `description` и `counterName` (в документе — `counterparty`):
пробелы сжаты, секреты скрыты `redact_view`, длина до 300 знаков. Поля, которого банк не прислал, в документе нет.
Повторное чтение без текста сохранённый текст не стирает. Миграция `122_fin_mono_texts.sql` меняет только
`fin_mirror_mono_month`: значения попадают в `description` и `counterparty_raw` той же строки (ключ
`external_hash`), второй проводки нет, ответ владельца (`status`, `explanation`, `category`) не меняется.
`updated_at` растёт только при изменении строки, на него опирается повторный разбор Финансиста.
Сам накат переносит из готовых документов только эти два поля у существующих операций с тем же счётом и месяцем.
Суммы, балансы, счета и число строк он не меняет, даже если зеркало разошлось с документом.
У покупок по карте банк обычно даёт только `description`, поэтому `counterparty_raw` там пуст.

Описание видно владельцу в ленте. Модели Финансиста уходит метка `counterparty_raw`, описание не уходит
(`financier.md`, «Что уходит Брокеру»). Операции мамы в контур Финансиста не входят.

**Дочитать историю.** `mono_rescan.rescan` (`python -m dashboard.console.finance.mono_rescan self|mother` в
контейнере, где идёт синхронизация: `vera3-dashboard` при `FINANCE_SYNC=inproc`, `vera3-finance` при `service`) переводит курсоры счетов профиля на текущее время. Сам он банк не вызывает: обычный
цикл `mono_sync.tick` идёт назад до даты подключения окнами до 31 дня, один запрос на профиль за 65 секунд.
С 01.01.2026 на конец декабря это 12 окон на счёт: около 72 запросов и 2,5 часа для 6 счетов, 48 запросов и
1,5 часа для 4 счетов вместе со свежими чтениями. Повторный запуск безопасен. Пока чтение идёт, в «Источниках» стоит
«Выписка догружается». Сначала накатить 122 и выпустить код, затем запускать.

Повторный накат 095 возвращает прежнюю функцию, после него нужен 122. Откат — `rollback/122_fin_mono_texts.down.sql`.
Тесты: `tests/unit/test_finance_mono_texts.py`, `tests/integration/test_finance_mono_texts_pg.py`.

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
право ключа нужно. Проход — `ledger_tick()`, раз в 15 минут, бюджет 240 с.
Если бюджет вышел, следующий проход продолжает с сохранённого курсора.
Страница сохраняется до чтения следующей: в памяти не больше одной страницы (50 или 100 строк), окно и год
целиком не накапливаются.

**Один читатель на ключ.** Карта и история читают Bybit одним ключом, лимит частоты у них общий.
`bybit_guard.hold(scope)` берёт блокировку Postgres на время транзакции: она действует между процессами и
репликами и снимается сама при падении, перезапуске или обрыве соединения. История берёт ключ на один запрос
(не дольше `REQUEST_BUDGET`, 15 с) и не ждёт: если ключ занят, проход заканчивается (`bybit_guard.Busy`),
курсоры остаются, следующий проход продолжит. Карта ждёт до `CARD_WAIT` (20 с) и встаёт в очередь раньше
следующего запроса истории. Если за это время ключ не освободился, цикл карты повторит через 5 минут, а
кнопка сверки ответит 409. `bybit_guard.lock_key` — номер блокировки, ключ API из него не восстановить.
Проверка баланса при подключении ключа (`bybit_setup.connect`) блокировку не берёт.

**Включение в пульте.** Флаг `FINANCE_BYBIT_LEDGER=off|on`, по умолчанию `off`, любое другое значение — `off`
(`bybit_worker.ledger_enabled()`).
При `on` и `FINANCE_SYNC=inproc` пульт запускает `bybit_worker.ledger_loop()` отдельной задачей: первый проход
через минуту после старта, долгая загрузка не задерживает карту Bybit, Mono и курсы. Пульт пересоздаётся
командой `docker compose up -d --no-deps dashboard`. Результат по ручкам:

```sh
docker exec vera3-postgres psql -X -U vera -d vera -c "SELECT endpoint, to_timestamp(cursor_ms/1000), last_ok_at, ret_code, missing_permission, imported FROM fin_sync_state WHERE source='bybit' ORDER BY endpoint"
```

Пополнения и выводы — проводки: они появятся в ленте, а операции за последние двое суток ещё и во Входящих и
у Финансиста. Откат — `off` и пересоздание пульта: чтение прекращается, загруженные строки остаются.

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
перепроверяет расписание не реже раза в 15 минут.

По действующему плану службу не включаем: циклы работают в пульте (`FINANCE_SYNC=inproc`),
профиль `finance` выключен, таблицы `fin_*` остаются в общей базе. Два процесса с циклами
одновременно не запускать: резерв заданий есть у Mono и карты Bybit, у курсов и истории Bybit его нет.

## Переключатель чтения `FINANCE_READ` (F1)

Адаптер `dashboard.console.studio_team.finance_read` стоит рядом с `studio_team.state` и
используется только для чтения вида `finance` (ручные записи) на страницах: список и итоги
(`api`), календарь (`calendar_api`), обзор (`overview`), остатки (`balances.read` для показа) и
предпросмотр разбора (`history_preview`). Запись и чтение перед записью (`edit`, `find` внутри `atomic`)
остаются на KV; хранилища `finance_mono`, `finance_mono_month`, `finance_bybit` тоже на KV.

| Значение | Что делает |
|---|---|
| `kv` (по умолчанию) | как раньше, таблицы не читаются |
| `shadow` | читает KV и таблицы, отдаёт KV, в журнал `dashboard.finance_read` пишет число расхождений (`kv=N pg=N differ=D`, без сумм и секретов) |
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

**Счётчики.** Итог каждого чтения пишет `studio_team.finance_read_stats` в `console_studio_items`: вид
`finance_read_stats`, один документ на режим, день (ICT) и запуск пульта (`process`: время старта и случайная метка).
После перезапуска начинается новый документ, прежние остаются. Они переживают
пересоздание контейнера и не зависят от уровня журнала: INFO пульта в журнал не попадает, поэтому строки
`differ=0` там не видно. Сумм, названий и id записей в счётчиках нет, от ошибки хранится только её тип.
В режиме `kv` ничего не пишется.

Счёт сначала копится в памяти, затем одна фоновая задача пишет итог целиком в своей короткой транзакции, без общей
блокировки Студии. Страница её не ждёт, транзакция вызывающего кода от неё не зависит. Если запись не удалась за
2 с, чтения не теряются: итог остаётся в памяти, повтор идёт каждые 30 с и дописывает всё сразу, в документе растёт
`failed_writes`. Повтор счёт не удваивает. При остановке пульт дописывает итог и ставит `stopped_at`
(`finance_read_stats.stop`; `drain` — только дописать). Прерванный без отметки процесс мог унести в памяти чтения
после поля `at`, обычно это доли секунды, а при недоступной базе — всё время сбоя.

Все чтения через `finance_read.rows` идут из GET-страниц вне транзакций записи: `api.get_dashboard`,
`overview.read`, `balances.read`, `calendar_api.refresh_forecast`, `history.history_preview`. `finance_read.find`
сейчас никто не вызывает. Внутри `atomic` используется `studio_team.state`.

| Поле | Значение |
|---|---|
| `same`, `differ` | `shadow`: сравнения без расхождений и с ними; `documents_differ` — сумма разошедшихся документов |
| `table`, `stale` | `pg_fallback`: ответ отдан из таблиц; зеркало отстало, ответ из KV |
| `error` | таблицы не прочитались, ответ из KV |
| `last_problem` | время, исход и тип последней ошибки или расхождения |
| `reads` | все чтения этого запуска за день, равно сумме исходов |
| `failed_writes`, `last_failed_write` | сколько раз запись не удалась, время и тип последнего сбоя |
| `stopped_at` | пульт остановлен штатно, итог полный |

```sh
docker exec vera3-postgres psql -X -U vera -d vera -c "SELECT id, body FROM console_studio_items WHERE kind='finance_read_stats' ORDER BY id"
```

В `shadow` KV и таблицы читаются двумя запросами: правка владельца между ними даёт одиночное расхождение.
Проверьте его по `finance_parity()` и повторным чтением.

«Расхождений нет» можно сказать, только если у всех документов режима за период `differ` и `error` равны 0, а
`stopped_at` стоит у всех запусков, кроме текущего. Запуск без отметки — неизвестный остаток, период надо повторить.
Отметка ставится в последнем документе запуска. Проверка:

```sh
docker exec vera3-postgres psql -X -U vera -d vera -c "SELECT body->>'mode' AS mode, body->>'process' AS process, sum((body->>'reads')::int) AS reads, sum((body->>'differ')::int) AS differ, sum((body->>'error')::int) AS error, sum((body->>'failed_writes')::int) AS failed_writes, max(body->>'at') AS last_read, max(body->>'stopped_at') AS stopped_at FROM console_studio_items WHERE kind='finance_read_stats' GROUP BY 1, 2 ORDER BY 2"
```

Включение: `FINANCE_READ=shadow` в `.env`, перезапуск пульта (`docker compose up -d --no-deps dashboard`).
Обычная выкладка тоже выполняет `docker compose up -d`, поэтому правка `.env` вступит в силу и с ближайшей из них.
Открыть список, календарь, обзор, остатки и предпросмотр разбора, сделать обычную правку записи и открыть их снова.
Когда `same` растёт, а `differ` и `error` равны 0, включить `pg_fallback` и проверить так же: растёт `table`,
а `stale` и `error` равны 0. Нулевой `same` или `table` значит, что чтений не было, а не что всё совпало.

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
