# Офис v2 — конструктор агентов и AgentRunner (E9)

Агент = **модель из брокера** + **коннекторы** (ссылки на права хаба) + **задания** (с
триггерами). Исполнитель Офиса (`app=vera`) и персона SIM (`app=sim`) — частные случаи одной
схемы: [`agent-def.schema.json`](./agent-def.schema.json) (`$id …/agent-def/e9-2`). Решения:
baseline v1 п. 3 (общий контракт + две реализации, общий пакет — позже), Дима #8616 (промты
минимальные, без запретительных блоков; SIM — тоже агент), ревью Dot #8688/#8691.

**Статус — модельный каркас, не конструктор доступов** (Dot #8688): определения, версии,
задания и запуск модели есть; коннекторы объявляются и хранятся, но в запуск **не передаются**,
пока агент не привязан к правам хаба с их пересечением (см. «Коннекторы»).

## Определение агента: строгий вход

`shared/vera_shared/office/agents/draft.py`. Сервер не «нормализует» вход молча: неканоничное
значение отвергается так же, как публичной схемой (тест сверяет оба на одном наборе).

- `AgentDraft(agent_def_id, name, model, app, persona, connectors, active)`; `check_agent`
  (`InvalidDraft`), `agent_draft_from` — тело запроса пульта: закрытый набор полей
  `AGENT_KEYS`, неизвестное поле — 422; id — `check_id`.
- `active` — строго `bool`, по умолчанию `false`; строка или число отвергаются, а не включают
  агента.
- `model` — id модели брокера; `persona` — минимальная: роль, задача, критерий готовности,
  куда докладывать.

### Коннекторы

`Connector(grant, tools)`: `grant` — право хаба в каноничной форме `проект` или
`проект/апстрим` (`check_grant`: проект из `PROJECTS`, слаг — `valid_slug`, без верхнего
регистра и хвостового `/`); `tools` — необязательный короткий список имён инструментов
(≤20, `[a-z0-9_]`). Других полей и вложенности нет, секретов нет — они живут только в
`hub_upstreams.secret_enc`. `parse_connectors` — список ≤16, `grant` уникален. В БД:
`agent_connectors.connector = grant`, `scope = {"tools": [...]}`.

Условия до включения коннекторов в запуск (Dot #8688), следующим этапом: у агента своя
запись прав в хабе; при загрузке — пересечение запрошенных `grant/tools` с действующими
`hub_agents.allow`; загрузка только по авторизованному контексту. До этого
`load_for_run` возвращает `AgentDef.connectors = ()`.

### Задания и триггеры

`AssignmentDraft(assignment_id, agent_def_id, prompt, output_schema, priority, deadline_s,
schedule)`; `check_assignment`, `assignment_draft_from` (закрытый набор `ASSIGNMENT_KEYS`,
`deadline_s` — строго целое 1..86400). `output_schema` — валидная JSON Schema с
`type=object` (`check_output_schema`, иначе `InvalidSchema`). Триггер `schedule`: cron из 5
полей или событие `on:<вид>` (`check_schedule`); `None` — ручной запуск. Планировщик,
исполняющий `schedule`, — следующий этап.

## Включение: каталог брокера

`office/agents/activation.py`: `check_activation(model, priorities, catalog)` — модель есть в
каталоге брокера, подписочная, и каждая полоса заданий (`interactive`/`batch`) ей доступна.
Каталог — `ModelGateway.catalog` (адаптер AIbroker, B1, поток SOL A); пока его нет,
`current_catalog()` возвращает `None`, и агента можно сохранить **только выключенным**.
Проверка идёт при сохранении активной версии и при добавлении задания к активной версии.

## Версии, запуск, пульт

`office/agents/builder.py` (SQL — `office/agents/repository.py`: `latest_version`,
`insert_version`, `def_row`, `connectors_of`, `latest_defs`, `history`,
`insert_assignment`, `assignment_row`, `assignments_of`):

- `save_agent_def(draft, expected_version, changed_by, catalog)` — правка = **новая версия**
  (`expected_version + 1`, 0 — новый агент), прежние не меняются. Устаревшая версия или гонка
  → `AgentVersionConflict` (409 с `current_version`).
- `get_agent_view(id, version)` (с заданиями этой версии), `list_agent_defs(app)` (последние
  версии), `agent_history(id)`; нет агента → `AgentNotFound`.
- `add_assignment(draft, catalog)` — задание привязано к последней версии агента.
- `load_for_run(assignment_id, app)` → `(AgentDef, Assignment)` порта по **точной версии**
  задания и только если агент этой версии активен и принадлежит `app` (авторизованный
  контекст: раннер Веры не загрузит задание SIM и наоборот). Новая версия агента не
  подменяет модель у старых заданий.

Пульт (dashboard, только владелец, JSON, POST — same-origin, `changed_by = "owner"`) —
`services/dashboard/src/dashboard/office_agents_routes.py`:

| Метод | Путь | Ручка |
|---|---|---|
| GET | `/office/agents?app=vera\|sim` | `office_agents` |
| GET | `/office/agents/{id}?version=` | `office_agent` (с заданиями версии) |
| GET | `/office/agents/{id}/history` | `office_agent_history` |
| POST | `/office/agents/{id}` `{expected_version, name, model, app, persona, connectors, active}` | `office_agent_save` |
| POST | `/office/agents/{id}/assignments` `{assignment_id, prompt, output_schema, priority, deadline_s, schedule}` | `office_agent_assignment` |

Таблицы — миграция `071_agent_builder.sql`, дословно из DDL контракта E0 (`agent_defs`,
`agent_connectors`, `agent_assignments`) + индекс заданий по агенту; модели
`db/models_agents.py` (`AgentDefRow`, `AgentConnectorRow`, `AgentAssignmentRow`). Только
добавляет, от 067/070 не зависит. Порядок: бэкап → 071 → проверка схемы → код.

## AgentRunner: общий контракт, две реализации

Порт — `office/ports/agent_runner.py` (e0-1): `run(AgentDef, Assignment, payload) →
RunResult(status ok|invalid_output|quota_wait|failed, output, model, details)`. Одинаково
в обеих реализациях (без изменения формы порта):

- `ok` — только при `output`, прошедшем `output_schema` (jsonschema 2020-12); иначе
  `output = None`, `details.errors` (`schema_errors`, до 5).
- Ответ читается одинаково: объект или текст, из которого берётся JSON-объект без ограждений
  и слов вокруг (`extract_json`, `parse_output` — тот же разбор, что
  `plan_check.extract_json` в SIM).
- Дедлайн задания держит сам раннер: не уложился → `failed`, `reason = "deadline"`.
- Квота → `quota_wait`, ровно один вызов модели агента: другой модели не пробуем.
- Задание чужого агента → `ValueError` до вызова модели: scope не общий.
- Промт минимальный: system = `persona` (если есть), user = `prompt` + вход JSON
  (`build_messages`).
- **Возможности объявлены явно** — `runner.capabilities`. `lanes` (`LANES`) — есть полосы
  брокера: `interactive` идёт в интерактивную полосу. Без `lanes` (SIM, его `LlmPort` полос
  не знает до S1) `interactive`-задание отклоняется до вызова: `failed`,
  `reason = "unsupported_priority"` — неподдерживаемый режим выключен, а не выдан за batch.

**Вера** — `office/agents/vera_runner.py`: `VeraAgentRunner(gateway: ModelGateway,
capabilities={"lanes"})` (`check_scope`, `build_messages`, `read_answer`), модель через брокер
(`label = agent:<agent>:<assignment>`, приоритет и дедлайн задания). Живой адаптер
`ModelGateway` (AIbroker, B1) — у потока SOL A.

**SIM** — `OfficeAgentRunner` в репозитории SIM (`sim/services/office_agent_runner.py`, PR
zapleoceo/sim#293), поверх `AgentRunner.ask` SIM; `capabilities` пустые.

### Общий контрактный набор

`tests/unit/agent_runner_contract.py` — версия набора **`e9-2`**, digest
**`8be0cb3cc578ec81d606085105fb831ff9222d4f738fcaaa63934442b5f8c5c0`**
(`suite_digest()`: sha256 файла без строки с меткой `port-import` и пустых строк). Набор не
знает бэкенда: реализация даёт `make_runner(ScriptedModel)`, её фейковый бэкенд пишет
`ModelCall` в `scripted.calls` и отвечает по `Reply(kind json|text|quota|fail|hang)`.
Случаи (`CASES`): `ok_output_passes_schema`, `missing_required_field_is_invalid_output`,
`wrong_field_type_is_invalid_output`, `non_json_text_is_invalid_output`,
`json_text_is_parsed`, `fenced_json_is_parsed`, `quota_is_quota_wait_without_fallback`,
`failure_is_failed`, `call_carries_agent_model_and_assignment_terms`, `prompt_is_minimal`,
`foreign_assignment_is_refused_before_any_call`, `interactive_needs_declared_lanes`,
`deadline_is_enforced_by_the_runner`.

SIM копирует файл дословно (кроме строки `port-import`) и сверяет версию и digest с этим
документом; `tests/unit/test_agent_runner_vera.py` падает, если набор изменили, а digest
здесь — нет. Изменение набора — новая версия и PR в обоих репозиториях.

Вера прогоняет набор через `ScriptedGateway` (`test_agent_runner_vera.py`) и подключена к
E0-набору портов (`test_office_ports_contract.py`, адаптер `vera`).

## Тесты

- `test_agent_builder.py` — одна схема для исполнителя и персоны; схема-документ и сервер
  отвергают одно и то же; каталог перед включением; версии, 409; точная версия и app при
  запуске; коннекторы не передаются в запуск.
- `test_agent_builder_api.py` — пульт (401/404/409/422).
- `test_agent_runner_vera.py` — общий набор на реализации Веры, digest для SIM.
- `tests/integration/test_agent_builder_pg.py` — 071 на Postgres: идемпотентна, FK, CHECK.
