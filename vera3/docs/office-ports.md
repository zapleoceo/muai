# Офис v2 — контракты портов E0 (заморожено, версия `e0-1`)

План: baseline v1 (Fable + Dot/Astra, room #8632). Идентичность аренды —
[office-lease-identity.md](./office-lease-identity.md). Код портов —
`shared/vera_shared/office/ports/` (`CONTRACT_VERSION = "e0-1"`), DDL —
`infra/sql/office_v2_e0_contract.sql`, контрактные наборы —
`tests/unit/test_office_ports_contract.py`, проверка DDL —
`tests/integration/test_office_contract_ddl_pg.py`.

**Заморозка.** Имена, поля и семантика ниже — контракт для SOL A/B, Opus B и пульта.
Изменение — отдельный PR с согласия обоих семейств и новой `CONTRACT_VERSION`.
Добавить адаптер — можно без изменения контракта: адаптер + запись в списке набора +
зелёный контрактный набор.

## Принцип

Ядро знает только протоколы портов (`typing.Protocol`, `runtime_checkable`); всё внешнее —
адаптер. Новый сервис = адаптер + контрактный тест. Каждый порт сейчас реализован
только заглушкой (`…Stub`, бросает `NotImplementedError`), и контрактный набор на ней
обязан падать (strict xfail): так видно, что набор что-то проверяет.

## TaskSource — вход задач

`TaskSource.submit(principal, TaskSubmission) -> Submitted`.
`TaskSubmission`: `client_task_id, title, body, origin, trust_class
(owner|agent|service|external), result_recipient, context, attachments, project`.
`Submitted`: `task_id, created, payload_hash`.
Идемпотентность по `(principal, client_task_id)`: тот же `payload_hash` — та же задача
(`created=false`), иной — `IdempotencyConflict`. Первый адаптер — обёртка над
`office/intake.create_task` (055); далее MCP `room_task_intake` и пульт.
Заглушка: `TaskSourceStub`.

## Executor — исполнитель-экземпляр

`executor_id` = `instance_id` аренды. Права и tier выводит сервер из токена.

| Вызов | Вход | Выход | Семантика |
|---|---|---|---|
| `office_hello` | `Hello(runtime, machine, account, projects_available, max_parallel, resume, client_info)` | `Enrolled(executor_id, instance, epoch, status, tier, capabilities, ready_ttl_s)` | регистрирует instance (как `room_instance_hello`), статус `enrolling`; сервер шлёт пробный офер (`Offer.probe=true`), ответ на него → `ready` |
| `office_wait` | `instance, cursor, timeout_s ≤ 85` | `WaitResult(offers, cursor, ready_ttl_s)` | long-poll; держит готовность на `ready_ttl_s`, но не продлевает аренды задач; wake-событие лишь будит раньше; после reconnect — с `cursor` (replay пропущенного). `timeout_s > LONG_POLL_MAX_S` → `ValueError` |
| `office_accept` | `instance, offer_id, offer_epoch` | `Accepted(task_id, fencing_token, instance_id, epoch)` | атомарный CAS `sent → accepted` по `(offer_id, offer_epoch)` + новая аренда задачи на этот instance; проигравший — `OfferLost`. Единственный путь выдачи задачи из офера |
| `office_decline` | `instance, offer_id, offer_epoch, reason` | — | `reason`: busy, quota, no_repo, no_access, probe_failed, other |
| `office_state` | `instance, status, quota_state, quota_reset_at` | — | `status`: enrolling, ready, busy, sleeping, quota, offline, disabled; `quota_state`: ok, low, exhausted |

Типы: `Hello`, `Enrolled`, `Offer(offer_id, offer_epoch, task_id, round, probe,
expires_at, title)`, `WaitResult`, `Accepted`, `OfferLost`. Далее работа идёт
существующими `room_task_progress / release` с `instance` и `fencing_token`.
SLA засчитывает только успешный `office_accept` (baseline п. 4).
Заглушка: `ExecutorStub`. MCP-имена инструментов совпадают с именами методов.

## ModelGateway — модели через брокер

`ModelGateway.complete(model, Completion) -> Completed | QuotaWait | Failed`,
`catalog() -> tuple[ModelInfo, ...]`, `quota() -> dict`.
`Completion(request, priority interactive|batch, deadline_s, json_schema, label)`;
`Completed(output, model, job_id)`; `QuotaWait(retry_at, reason)`;
`Failed(reason, retryable)`; `ModelInfo(model, subscription, lanes)`.
Платного фолбэка нет: исчерпана квота — `QuotaWait`. Единственный адаптер — AIbroker
(`POST /v1/jobs`). Заглушка: `ModelGatewayStub`.

## AgentRunner — общий с SIM

`AgentRunner.run(AgentDef, Assignment, payload) -> RunResult`.
`AgentDef(agent_def_id, version, model, connectors, persona)`,
`Assignment(assignment_id, agent_def_id, prompt, output_schema, priority, deadline_s)`,
`RunResult(status ok|invalid_output|quota_wait|failed, output, model, details)`.
`status=ok` только при `output`, прошедшем `output_schema`. Контракт запуска и
результата, не общий scope: агент видит только свои `connectors`. Две реализации —
Vera и SIM, один набор тестов; общий пакет — когда контракт совпал и есть второй живой
адаптер (baseline п. 3). Заглушка: `AgentRunnerStub`.

## Notifier — уведомления

`Notifier.notify(Notice) -> Receipt`.
`Notice(recipient, kind status|task_card|closure|escalation|question, task_ref, text,
idempotency_key)`; `Receipt(state delivered|blocked|uncertain, channel,
provider_message_id, blocker)`. Повтор `idempotency_key` возвращает прежнюю
квитанцию; `uncertain` не переотправляется. Адаптеры: Telegram
(`office_notice_worker`), комната. Заглушка: `NotifierStub`.

## DDL новых таблиц

`infra/sql/office_v2_e0_contract.sql` — не миграция. Поток, которому нужна таблица,
переносит её блок дословно в свою добавляющую миграцию (068+).

| Таблица | Этап / поток | Ключевое |
|---|---|---|
| `office_executors`, `office_executor_events` | E1, SOL B | PK = `room_lease_instances.instance_id`; `ready_until` — серверный TTL готовности |
| `office_offers` | E3/E4, Opus A | уникальный частичный индекс: один `accepted` на `(room, task_id, offer_epoch)` |
| `office_routing_rules` | E2, SOL A | `(task_type, version)` уникально; `changed_by`, `reason` |
| `office_task_pins` | E2, SOL A | executor или model; ниже доступов, квоты и текущей аренды |
| `office_triage_results` | E5, SOL A | `source` model/rules; после accept не отзывает |
| `office_guards`, `office_guard_hits` | E7, Opus B | `mode` off/observe/enforce; `would_block` |
| `agent_defs`, `agent_connectors`, `agent_assignments` | E9, P9 | версия определения в PK; `app` vera/sim |

Уже в проде (067): `room_lease_instances`, `room_tasks.holder_instance/holder_epoch`.

## Словарь событий

Журнал задачи (`room_task_events.kind`, CHECK из миграции 060) — без изменений:
`created, claimed, heartbeat, progress, paused, resumed, review, blocked, unblocked,
question, answered, ack_answer, handoff_offer, handoff_accept, released, done,
lease_expired, watchdog_action, waiting, delegated_attestation, metadata_updated,
cancelled, recovered, start_approved, wait_resolved, rebind, run_unverified,
question_closed`.

E0 начинает писать `rebind`: `data = {mode: rebind|takeover, from_instance,
to_instance, epoch}`. `claimed`/`heartbeat`/`progress`/`done` несут `fencing_token`.

Новые виды Офиса (пишутся с этапа, указанного в скобках; в CHECK добавляются
миграцией того этапа):

| Где | Вид | Данные |
|---|---|---|
| `office_executor_events` (E1) | `hello`, `probe_sent`, `probe_ok`, `probe_failed`, `ready`, `sleeping`, `quota`, `offline`, `disabled`, `resumed` | `epoch`, `reason` |
| `room_task_events` (E3) | `offer_sent`, `offer_declined`, `offer_expired`, `offer_withdrawn` | `offer_id, offer_epoch, executor_id, round` |
| `room_task_events` (E4) | `offer_accepted` | то же + `fencing_token`; единственное событие, считаемое SLA |
| `room_task_events` (E5) | `triaged`, `reassigned` | `triage_id, source, reason` |
| `office_guard_hits` (E7) | строка таблицы, не вид события | `guard_key, mode, action, would_block` |
| `room_task_events` (E6) | `deployed` | `deployed_ref`, сверка SHA на сервере |
