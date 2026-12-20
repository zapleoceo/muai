# Сервер-диспетчер (D1, «Офис с нуля»)

Карточка `office-redesign-d1-server-dispatcher`. Основа — T1 §4.3 (три шага
очереди Брокера; цель SLA — 1 минута по решению владельца #13630, в T1 было 15 с), §13.3 (шаги для ленты), решение владельца после v4 (правила владельца),
§17.5 (финансовые входящие — Финансисту), §18.3 (порядок частей промпта).

Код: `services/dispatcher/src/server_dispatcher/`. Отдельная служба, не процесс пульта.
Пульт и служба используют общие задания Входящих и транзакцию записи решения.
Старые обработчики Пульта остаются резервом.

## Статус и режимы

`DISPATCHER_MODE` (`mode.py`, `dispatcher_mode()`): `off` | `shadow` | `live`. **По умолчанию `off`**,
незнакомое значение тоже считается `off` — опечатка службу не включит.

| Режим | Что делает |
|---|---|
| `off` | ничего: не читает входящие, не зовёт модели |
| `shadow` | решает каждое новое входящее и пишет решение, шаги и замер SLA **только в свою таблицу**. Карточек не создаёт, сообщений не шлёт, `inbox_items` и `inbox_attempts` не меняет |
| `live` | берёт задания из `inbox_job`, получает решение на `agent.office` и сохраняет квитанцию, карточку и передачу исполнителю штатным путём Пульта |

В рабочем режиме Брокер сначала подтверждает маршрут запросом `GET /v1/queues/{name}/readiness?require_subscription=true`
с ключом проекта. Проверка не создаёт заданий. При отказе служба сохраняет причину и
оставляет задания резервным обработчикам Пульта. Их вызовы модели идут по бесплатному маршруту.

Рабочий пульс хранится в `console_studio_items` (`dispatcher_runtime/live`). Поля
`checked_at` и `status` показывают успешность последнего прохода,
`last_result_at` и `last_item_id` подтверждают последнее сохранённое решение.
Пульт передаёт первичный разбор службе при режиме `live` и успешном пульсе не старше
60 секунд. Записи `specialist` и `fallback` по-прежнему завершает Пульт.
`job_delegated_event()` выбирает для него только уже переданные входящие.
Очередь передачи карточек исполнителям работает в Пульте постоянно.
Оба обработчика первичного разбора получают аренду задания в одной очереди.
Проверка аренды перед записью защищает результат от позднего ответа прежнего обработчика.

`run_live()` проверяет маршрут, получает аренду задания и передаёт его обработчику Пульта.
После сохранения обработчик возвращает `DispatcherReceipt` с идентификатором входящего и
подтверждением записи карточки, если она нужна. `record_batch()` сохраняет попытки обращения
к модели в той же транзакции. Пульт проверяет `configured_live()` и читает рабочий пульс
через `read_state()`. Этот же вызов возвращает данные для паспорта диспетчера.

### Проверка и возврат к прежнему разбору

1. Проверить учёт миграции 105, готовность фактической очереди и результат резервного копирования.
2. Задать профиль `dispatcher` и `DISPATCHER_MODE=live`, применить конфигурацию к Пульту и
   службе. Пульт продолжит резервный разбор, пока рабочий пульс не появится.
3. На контрольном входящем проверить одну квитанцию, одну карточку, приём исполнителем
   и выбранную модель. Отдельно остановить службу на стенде и проверить следующее входящее
   после истечения пульса.
4. Для возврата установить `DISPATCHER_MODE=off`, применить конфигурацию к Пульту и
   остановить службу. При аварийной остановке Пульт продолжит разбор после истечения
   пульса. Откат кода и режима сохраняет задания, квитанции и замеры.

Прямые карточки Room и сообщения сторожа о блокировках сохраняют свои маршруты.
Доставка принимает оба прежних имени диспетчера и использует штатный резерв при
отсутствии приёма. Рабочий пульс Входящих подтверждает только первичный разбор.

## Решение по одному входящему

`decide(item, ports, idem_prefix=…)` в `decide.py` возвращает `Decision` и ничего не пишет.
Зависимости приходят через `Ports` (`ContextPort`, `QueuePort`, загрузчик правил, часы), в
тестах их заменяют подделками.

| Отметка от `received_at` | Шаг | При срыве |
|---|---|---|
| сразу | `by_rule` (`rules.py`, `RuleHit`): операция банка → `to_finance`; уже связано с карточкой → `assign`; уведомление → `no_action`; старше 7 дней → `no_action` | — |
| сразу | правила владельца `load_owner_rules()` → `OwnerRules` | — |
| до 1,8 с | `ContextClient.event` — `POST /context/event` Веры (V1), дедлайн 1,5 с | работаем без контекста (`ContextResult` с `outcome` timeout/error) |
| до 57 с (`MODEL_UNTIL_MS = SLA_MS − 3 с`) | `QueueClient.ask` — один вызов `POST /v1/jobs?queue=agent.office`, клиентский дедлайн `min(8,7 с, 57 с − прошло)` | реакция `needs_owner`, `decided_by = rule:model_unavailable` |

Правила без модели смотрят только на поля входящего, без его текста. Если модели нечего
читать — в переписке из контекста нет текста и у входящего нет `summary` (`has_text`), —
решение принимает правило `rule:no_text` (`needs_owner`, показать владельцу), очередь не
вызывается.

Выход модели — строгий JSON T1 §4.3; `parse_verdict` превращает его в `Verdict` или бросает
`BadVerdict` (реакция вне списка, не JSON). Исполнителя модель не выбирает.

### Очередь Брокера: один вызов, без обходов

`QueueClient.ask` отправляет задание **ровно один раз**, с `Idempotency-Key =
<префикс>-<id входящего>`: повтор того же входящего не создаёт второго задания у Брокера.
Три шага разных поставщиков проходит сам Брокер внутри очереди (B1); их след
(`route.steps`) становится попытками решения.

У Брокера свой HTTP-клиент `broker_http(project_key)`: ключ `X-Project-Key` стоит заголовком по
умолчанию, поэтому с ним идут и отправка, и опрос `GET /v1/jobs/{id}`. Клиент brain-search
отдельный, ключ Брокера туда не уходит. Ответ Брокера не JSON-объект, нет `job_id`, опрос
вернул не JSON — исход `error` с кодом `bad_response`, а не исключение.

`classify_refusal(status, message)` → исход `QueueResult.outcome`:

| Ответ Брокера | Исход | `sla_state` |
|---|---|---|
| 403 (`model_not_allowed`, нет права) | `refused_policy` | `breach_queue` |
| `{"error": "request_cap_exhausted"}` или текст задания «daily/monthly budget cap reached» (`cap_message` Брокера) — только эти точные коды | `refused_budget` | `breach_queue` |
| 404 / 503 «очереди нет / выключены» | `queue_absent` | `breach_queue` |
| «no step answered», клиентский дедлайн | `timeout` | `breach_model` |
| прочее | `error` | `breach_model` |

Отказ по политике или бюджету (`QueueResult.refused`) — окончательный: ни повтора, ни
отката на capability или другую очередь. Клиент B3 (`queue_route.py`) при «очереди нет»
переходит на capability; диспетчер этот путь не использует, потому что T1 требует ходить в
модели только через именованную очередь. Пока очереди `agent.office` на Брокере
нет, тень честно пишет `queue_absent`.

### Правила владельца

`load_owner_rules()` (`owner_rules.py`) читает текст на **каждое** решение, поэтому правка
владельца действует без выката. Порядок тот же, что у действующего диспетчера пульта
(`console/inbox/dispatch.py::owner_rules`): поле экрана (`console_studio_items`, kind `inbox`,
id `rules`) → `INBOX_OWNER_RULES` → правило по умолчанию про SinOS и IT STEP (`DEFAULT_RULES`
побайтно совпадает, это проверяет тест). Версия — из записи или первые 8 знаков SHA-256
текста; она попадает в шаг `owner_rules` и в решение.

Отличия от пульта, все в сторону «правило не теряется»:

| | Пульт | Сервер-диспетчер |
|---|---|---|
| ключ T1 `console_prefs['dispatcher.rules']` | не читает | читает после экрана, до env (пока его никто не пишет) |
| пустой текст на экране | правил нет | идёт дальше по порядку |
| длина | без предела | до 4000 знаков |

### Промпт

`build_prompt(rules, item, context)` → `Prompt` (`stable`, `variable`; `messages()` — пара
system/user). Неизменная часть идёт первой и побайтно одинакова между входящими (цель, что
есть, хороший результат, правила владельца) — так её кеширует провайдер (T1 §18.3).
Изменчивое — источник, вид, суть входящего (`summary`), автор, до 8 сообщений переписки по 600
знаков — в конце.

## SLA и шаги

Часы идут от `inbox_items.received_at` (если его нет — от `occurred_at`), а не от момента,
когда служба взяла входящее: задержка доставки до службы входит в SLA. `Trace`
(`trace.py`) считает `elapsed_ms()` и `left_s(отметка)`; `Trace.add` пишет шаг
`{at, step, state, ms, detail}` — тот же вид, что у `inbox_items.steps` (I1), плюс короткий
код в `detail`. Шаги: `picked`, `rule`, `owner_rules`, `context`, `model`, `decided`.

`sla_state(decision_ms, breach)`: срыв очереди или модели называется прямо
(`breach_queue`, `breach_model`), иначе `in_time` (≤ `SLA_MS` = 60 000 мс, 1 минута — решение владельца #13630) или `late`.

## Что не попадает в журнал

В журнал службы и в `detail` шагов идут только коды исхода, имена очередей и моделей, номер
входящего. Текст сообщения, тела ответов Брокера и Веры, ключи (`X-Project-Key`,
`X-Internal-Secret`) не пишутся нигде; `QueueResult` хранит только код ошибки.

## Служба и тень

Контейнер `vera3-dispatcher` (`services/dispatcher/Dockerfile`, `python -m
server_dispatcher.service`). В `infra/docker-compose.yml` он выключен дважды: без
`COMPOSE_PROFILES=dispatcher` не стартует вовсе, а с профилем при `DISPATCHER_MODE=off`
только отмечает пульс (`/tmp/dispatcher-alive`) и не трогает базу. В режиме `shadow` пульс
отмечается только после удачного прохода: зависшая или падающая тень видна по healthcheck.

**Тень тратит деньги**: на каждое входящее с текстом — один вызов очереди Брокера (до трёх
шагов поставщиков). По решению владельца #13630 отдельного проекта Брокера и отдельного лимита
нет: служба работает на ключе проекта Веры `BROKER_PROJECT_KEY` в общем лимите Веры, а модели
берёт из единой очереди Офиса `agent.office`, которую строит B2. Пока `agent.office` на Брокере
нет, диспетчер остаётся выключенным (`DISPATCHER_MODE=off`, профиль не включён); если включить
раньше, каждое решение честно запишется как `queue_absent`.

| Переменная | Значение |
|---|---|
| `DISPATCHER_MODE` | `off` (по умолчанию), `shadow` или `live` |
| `DISPATCHER_QUEUE` | имя очереди Брокера, по умолчанию `agent.office` — единая очередь Офиса (B2, #13630) |
| `BROKER_URL` | Брокер |
| `BROKER_PROJECT_KEY` | ключ проекта Веры, общий лимит Веры (#13630) |
| `SEARCH_URL`, `INTERNAL_SECRET` | brain-search для `/context/event` |

`missing_config()` возвращает имена незаданных переменных; в режиме `shadow` без них служба
пишет в журнал только эти имена и остаётся в простое. `build_ports()` собирает зависимости
решения из окружения: `build_ports(search, broker)` — клиент brain-search без ключа Брокера и
клиент `broker_http(BROKER_PROJECT_KEY)`.

`run_shadow(ports, stop)` раз в секунду вызывает `shadow.pass_once(ports, cursor)`:
`vera_shared.inbox.repo.after(id, since=…)` читает новые `inbox_items` за последние 10 минут
(старое после простоя задним числом не разбирается; строки без `received_at` не берутся),
`shadow_store.seen()` отсекает уже решённые, до 4 решений идут параллельно, каждое
записывается `shadow_store.record()`.

Входящее не выпадает из замера. Если решение упало исключением, пишется строка
`failed_decision()`: `needs_owner`, `decided_by = rule:error`, `sla_state = breach_model`, шаг
`error` с именем типа ошибки. Если не удалась сама запись, курсор останавливается перед первым
незаписанным входящим и следующий проход берёт его снова (повтор безопасен: `seen()` и
`Idempotency-Key`). Раз в 10 минут в журнал уходит сводка
`shadow_store.sla_summary()` → `SlaSummary` за час: число решений, доля ≤ 1 мин (SLA_MS), p95, доля
запасного правила.

### Что пишет тень

Только таблицу `dispatcher_shadow` (миграция 105, модель `DispatcherShadowRow`): одна строка на
входящее, ключ — `item_id`. `record()` — `INSERT … ON CONFLICT DO NOTHING`: первое решение
побеждает, повтор (перезапуск, второй проход) ничего не перезаписывает, а `seen()` не даёт
второй раз звать модель. Поля: реакция, `decided_by`, `decision_ms`, `sla_state`, версия
правил, суть и причина модели до 300 знаков, предложение (`needs_reply`, `task`,
`same_task_id`, `confidence`), попытки шагов очереди и шаги. Текста сообщения нет. Внешнего
ключа на `inbox_items` нет намеренно: тень не берёт блокировок на чужих строках.

`inbox_items`, `inbox_attempts`, карточки Комнаты, отправители сообщений служба не трогает;
`agents.pick` не вызывается.

### Включение тени и замер

1. Накатить `infra/migrations/105_dispatcher_shadow.sql` (`scripts/apply_migration.sh`, после
   бэкапа).
2. В `.env` сервера: `COMPOSE_PROFILES=…,dispatcher`, `DISPATCHER_MODE=shadow`; `docker compose
   up -d dispatcher`.
3. Через сутки:

```sql
SELECT count(*) AS decided,
       round(100.0 * count(*) FILTER (WHERE decision_ms <= 60000) / count(*), 1) AS in_time_pct,
       percentile_disc(0.95) WITHIN GROUP (ORDER BY decision_ms) AS p95_ms,
       round(100.0 * count(*) FILTER (WHERE decided_by = 'rule:model_unavailable') / count(*), 1)
         AS fallback_pct
FROM dispatcher_shadow WHERE decided_at >= now() AT TIME ZONE 'UTC' - interval '1 day';
```

Остановка: `DISPATCHER_MODE=off` или убрать профиль — таблица перестаёт пополняться.

Откат схемы: `infra/rollback/105_dispatcher_shadow_down.sql` (сначала остановить службу).
Таблица переименовывается в `dispatcher_shadow_105_saved` вместе с первичным ключом и индексом,
строка 105 удаляется из `schema_migrations`; повторный откат дописывает остаток в сохранённую
таблицу. После отката 105 накатывается заново чисто. Сохранённую таблицу удалять отдельно,
решением владельца.

## Тесты

`tests/unit/test_server_dispatcher_core.py`: `test_off_by_default`,
`test_sla_measured_from_receipt`, `test_sla_counts_delay_before_pickup`,
`test_policy_or_budget_refusal_is_never_retried_elsewhere`,
`test_budget_refusal_from_job_is_final`, `test_no_secrets_or_contents_in_logs`,
`test_owner_rules_change_without_redeploy` и остальные проверки правил, промпта и разбора.

`tests/unit/test_server_dispatcher_shadow.py`: `test_shadow_writes_only_its_own_table` (снимок
всех таблиц, кроме тени, до и после прохода), `test_shadow_idempotent_per_item`,
`test_service_off_by_default_stays_idle`, `test_shadow_without_config_stays_idle`,
`test_shadow_log_has_no_contents`, `test_sla_summary`, `test_failed_decision_still_measured`,
`test_cursor_held_at_first_unrecorded_item`, `test_heartbeat_only_after_successful_pass`,
`test_shadow_real_path_with_keyed_broker` (настоящие клиенты против HTTP-мока Брокера, который
отвечает 401 на любой запрос без ключа).

`tests/integration/test_dispatcher_shadow_pg.py` (живой Postgres): миграция 105 идемпотентна и
проверяет `sla_state`; `test_migration_105_up_down_up_keeps_rows` — накат, откат, повторный
откат, накат, откат с дописыванием; `test_shadow_real_path_writes_only_its_own_table_pg` и
`test_shadow_writes_only_its_own_table_pg` — md5 всех строк каждой таблицы схемы, кроме тени,
до и после прохода совпадают (в том числе когда решение упало).
