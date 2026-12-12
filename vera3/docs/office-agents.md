# Офис v2 — конструктор агентов и AgentRunner (E9)

Агент = **модель из брокера** + **коннекторы** (права хаба) + **задания** (с триггерами).
Исполнитель Офиса (`app=vera`) и персона SIM (`app=sim`) — частные случаи одной схемы:
[`agent-def.schema.json`](./agent-def.schema.json) (`$id …/agent-def/e9-1`). Решения:
baseline v1 п. 3 (общий контракт + две реализации, общий пакет — позже), Дима #8616
(промты минимальные, без запретительных блоков; SIM — тоже агент).

## Определение агента

`shared/vera_shared/office/agents/draft.py`:

- `AgentDraft(agent_def_id, name, model, app, persona, connectors, active)`;
  `check_agent` — проверка (`InvalidDraft`; коннекторы — `clean_connectors`, id — `check_id`), `agent_draft_from` — тело запроса пульта.
- `model` — id модели брокера (`ModelGateway.catalog`); платного фолбэка нет.
- `connectors` — **права хаба** в форме `hub_agents.allow`: `проект` или `проект/апстрим`
  (`normalize_allow` из `vera_shared.hub.names`, тот же разбор, что у хаба) → `scope`
  (необязательные уточнения). Секретов здесь нет: ключ scope, похожий на секрет
  (`secret`, `token`, `password`, `api_key`, `auth`, `credential`, `cookie`), отвергается —
  секреты живут только в `hub_upstreams.secret_enc`.
- `persona` — минимальная: роль, задача, критерий готовности, куда докладывать.

Задание: `AssignmentDraft(assignment_id, agent_def_id, prompt, output_schema, priority,
deadline_s, schedule)`; `check_assignment`, `assignment_draft_from`. `output_schema` —
валидная JSON Schema с `type=object` (`check_output_schema`, иначе `InvalidSchema`).
Триггер — `schedule`: cron из 5 полей или событие `on:<вид>` (`check_schedule`); `None` —
только ручной запуск. Планировщик, который исполняет `schedule`, — следующий этап
(в этом PR только определение и проверка).

## Версии и пульт

`office/agents/builder.py` (SQL — `office/agents/repository.py`: `latest_version`,
`insert_version`, `def_row`, `connectors_of`, `latest_defs`, `history`,
`insert_assignment`, `assignment_row`, `assignments_of`):

- `save_agent_def(draft, expected_version, changed_by)` — правка = **новая версия**
  (`expected_version + 1`, 0 — новый агент), прежние не меняются. Устаревшая версия или
  гонка двух правок → `AgentVersionConflict` (409 с `current_version`).
- `get_agent_view(id, version)`, `list_agent_defs(app)` (последние версии),
  `agent_history(id)`; нет агента → `AgentNotFound`.
- `add_assignment(draft)` — задание помнит версию агента на момент создания (аудит).
- `load_for_run(assignment_id)` → `(AgentDef, Assignment)` порта: запуск берёт
  **последнюю** версию агента, так что смена модели в пульте действует сразу;
  неактивная последняя версия → `AgentNotFound`.

Пульт (dashboard, только владелец, JSON, POST — same-origin, `changed_by = "owner"`) —
`services/dashboard/src/dashboard/office_agents_routes.py`:

| Метод | Путь | Ручка |
|---|---|---|
| GET | `/office/agents?app=vera\|sim` | `office_agents` |
| GET | `/office/agents/{id}?version=` | `office_agent` (с заданиями) |
| GET | `/office/agents/{id}/history` | `office_agent_history` |
| POST | `/office/agents/{id}` `{expected_version, name, model, app, persona, connectors, active}` | `office_agent_save` |
| POST | `/office/agents/{id}/assignments` `{assignment_id, prompt, output_schema, priority, deadline_s, schedule}` | `office_agent_assignment` |

Таблицы — миграция `071_agent_builder.sql`, дословно из DDL контракта E0
(`agent_defs`, `agent_connectors`, `agent_assignments`) + индекс заданий по агенту; модели
`db/models_agents.py` (`AgentDefRow`, `AgentConnectorRow`, `AgentAssignmentRow`). Только
добавляет, от 067/070 не зависит. Порядок: бэкап → 071 → проверка схемы → код.

## AgentRunner: общий контракт, две реализации

Порт — `office/ports/agent_runner.py` (e0-1): `run(AgentDef, Assignment, payload) →
RunResult(status ok|invalid_output|quota_wait|failed, output, model, details)`.
Уточнения E9 (без изменения формы порта):

- `ok` — только при `output`, прошедшем `output_schema`; иначе `output = None`.
- Ответ модели — объект или текст с JSON-объектом (`parse_output`); прочее —
  `invalid_output` с `details.errors` (`schema_errors`, до 5).
- Квота → `quota_wait`, ровно один вызов модели агента: другой модели не пробуем.
- Задание чужого агента (`assignment.agent_def_id ≠ agent_def.agent_def_id`) →
  `ValueError` до вызова модели: scope не общий, персона SIM не получает чужих доступов.
- Промт минимальный: system = `persona` (если есть), user = `prompt` + вход JSON
  (`build_messages`); больше сообщений нет.

**Вера** — `office/agents/vera_runner.py`: `VeraAgentRunner(gateway: ModelGateway)`
(`check_scope`, `build_messages`), модель через брокер (`label =
agent:<agent>:<assignment>`, приоритет и дедлайн задания). Живой адаптер `ModelGateway`
(AIbroker, B1) — у потока SOL A; до него раннер работает с любым `ModelGateway`.

**SIM** — адаптер над `sim/services/agent_runner.py` в репозитории SIM (отдельный PR).

### Общий контрактный набор

`tests/unit/agent_runner_contract.py` — версия набора **`e9-1`**, digest
**`34e9d53ddf225d31c0be631a040098356d659023d904eb083d7a418a9800f526`**
(`suite_digest()`: sha256 файла без строки с меткой `port-import` и пустых строк). Набор не знает
бэкенда: реализация даёт `make_runner(ScriptedModel)`, её фейковый бэкенд пишет
`ModelCall` в `scripted.calls` и отвечает по `Reply(kind json|text|quota|fail)`.
Случаи (`CASES`): `ok_output_passes_schema`, `missing_required_field_is_invalid_output`,
`wrong_field_type_is_invalid_output`, `non_json_text_is_invalid_output`,
`json_text_is_parsed`, `quota_is_quota_wait_without_fallback`, `failure_is_failed`,
`call_carries_agent_model_and_assignment_terms`, `prompt_is_minimal`,
`foreign_assignment_is_refused_before_any_call`.

SIM копирует файл дословно (кроме строки `port-import`) и сверяет версию и digest с этим
документом; `tests/unit/test_agent_runner_vera.py` падает, если набор изменили, а digest
здесь — нет. Изменение набора — новая версия и PR в обоих репозиториях.

Вера прогоняет набор через `ScriptedGateway` (`test_agent_runner_vera.py`) и подключена к
E0-набору портов (`test_office_ports_contract.py`, адаптер `vera`).

## Тесты

- `test_agent_builder.py` — одна схема для исполнителя и персоны; схема-документ и
  проверка Веры отвергают одно и то же; версии, 409, задания, запуск на последней версии.
- `test_agent_builder_api.py` — пульт (401/404/409/422).
- `test_agent_runner_vera.py` — общий набор на реализации Веры, digest для SIM.
- `tests/integration/test_agent_builder_pg.py` — 071 на Postgres: идемпотентна, FK, CHECK.
