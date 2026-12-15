# Студия Веры в пульте (бэкенд)

События, обязанности и вызовы инструментов описаны в [руководстве ИИ-департамента](ai-department.md).
Сохранённые процессы Studio и их прежние адреса остаются доступны.

Студия r04 (Vera OS) жила отдельным процессом ASGI со своим входом и файлом SQLite
`staff.db`. Теперь её бэкенд — часть пульта ([office-panel.md](./office-panel.md)): те же
роутеры в процессе дашборда, вход пульта, состояние в Postgres. Отдельного контейнера, порта,
nginx и SSO у Студии больше нет. Интерфейс (`static/studio/`) переносится отдельно и ходит
в те же пути `api/studio/...` относительно страницы пульта, что и в r04.

## Где живёт

| Модуль (`services/dashboard/src/dashboard/console/`) | Что |
|---|---|
| `studio.py` | профили E9 (`studio_agents`, `studio_history`, `studio_save`, `studio_run`), Брокер (`studio_result`, `studio_cancel`), настройки Веры (`studio_settings`, `studio_setting`); формы `Form`, `AgentForm`, `RunForm`, `SettingForm` |
| `studio_broker.py` | запросы к Брокеру ключом проекта Веры с меткой `vera-studio`: `request`, `fields`, `models`, `resolve_model`, `catalog`, `pool`, `usage`, `submit`, `brief`, `jobs`, `job_detail` |
| `studio_tasks.py` | задачи Офиса из Студии: `NewTask`, `create_office_task` (только Vera, Office, AIbroker) и те же действия, что у пульта |
| `protected.py` | подключённые проекты только для чтения: `is_protected_task`, `is_protected_guard` |
| `studio_team/api.py` | команда, права, процессы, запуски: `team`, `policy`, `preview`, `save_plan`, `start`, `plan_action`, `run_detail`, `decision`, `backfill`; формы `Toggle`, `Launch`, `Decision`, `Revision` |
| `studio_team/plans.py` | `Policy`, `Step`, `Plan`, `roster`, `current`, `save_policy`, `next_time`, `validate`, `save` |
| `studio_team/engine.py` | отправка и переходы запусков: `check_agent`, `send`, `enqueue`, `change`, `transition`, `advance`, `dispatch`, `cancel_quietly` |
| `studio_team/scheduler.py` | фоновый исполнитель: `advance_runs`, `due`, `poll`, `tick`, `loop`, `schedule_enabled`, `start_scheduler`, `stop_scheduler` |
| `studio_team/sources.py` | семь узких источников для агентов: `inputs`, `runtime`, `hub`, `office`, `performance`, `activity`, `access`, `spend`, `collect` |
| `studio_team/state.py` | документы Студии и транзакции: `clock`, `atomic`, `find`, `require`, `rows`, `recent_runs`, `put`, `edit`, `day_start`, `used_today`, `policy` |
| `studio_team/repo.py` | весь SQL Студии: `field`, `lock_all`, `get_body`, `upsert`, `list_bodies`, `count_attempts`, `hub_rows` |
| `studio_team/seed.py` | стартовый отдел r04 только как данные: `ROLES`, `FLOWS`, `seed_policies`, `seed_plans` — при старте не применяется |

Подключение — `mount_console`: `studio.api`, `studio_team.api.router`, `studio_tasks.router`
после роутеров пульта. Ни одна пара «метод + путь» не регистрируется дважды (FastAPI берёт
первый маршрут, дубль молча обошёл бы проверки) — это проверяет тест.

## API

Все пути — `/console/api/studio/...`. Каждый требует сессию пульта (`require_console`: 401 без
входа, 503 без таблицы отзывов). Каждая запись — ещё и `require_same_origin` (403 с чужого сайта).
Ответы и тела — как в r04 (`e3378950`).

| Метод и путь | Что |
|---|---|
| `GET agents`, `GET agents/{id}/history` | профили E9 приложения `vera` |
| `POST agents/{id}` | `AgentForm`: новая версия профиля; включение — только с моделью по подписке из каталога |
| `POST agents/{id}/run` | `RunForm`: одно задание Брокеру (тратит деньги) |
| `GET models`, `usage`, `pool`, `jobs`, `jobs/{job_id}` | каталог, расходы, сводка ключей, задания `vera-studio` |
| `POST jobs/{job_id}/cancel` | отмена только своего задания |
| `GET settings`, `POST settings/{key}` | восемь настроек мониторинга и нагрузки Веры |
| `GET team` | профили с правами и расходом лимита, процессы, запуски, 150 попыток, `now`, `scheduler_enabled` |
| `POST policy/{id}` | `Policy`: отдел, должность, руководитель, источники, получатели, лимит, правила |
| `GET preview/{id}` | что агент получит из источников, без модели |
| `POST plans/{key}` | `Plan`: этапы, согласования, расписание; версии агентов и прав закрепляются |
| `POST plans/{key}/run` | `Launch`: ручной запуск (идемпотентен по `request_id`) |
| `POST plans/{key}/pause\|archive` | `Revision` |
| `GET runs/{key}`, `POST runs/{key}` | запуск; `Decision`: `continue` (согласовать передачу) или `stop` |
| `POST backfill` | `Toggle`: пауза фоновой загрузки истории |
| `GET hub`, `GET runtime` | хаб MCP (без аргументов и ответов) и состояние источников |
| `POST tasks` | `NewTask`: задача в общей очереди Офиса, автоподбор выключен |
| `GET tasks/{room}/{id}` | карточка задачи (как `get_task` пульта) |
| `POST tasks/{room}/{id}/actions/{action}`, `POST …/answer` | действия владельца пульта |
| `POST guards/{key}`, `POST guards/{key}/rollback` | правила Офиса |

`scheduler_enabled` в `team` — значение `CONSOLE_STUDIO_SCHEDULER`: экран расписаний
показывает, что время запуска сохранено, но само по себе не сработает.

### Подключённые проекты только для чтения

SIM, Sniffer и Veranda (проект начинается с `sim`, `sniff`, `veranda`, `сим`, `сниф`,
`веранд`, а также задачи `vb-…`) — только просмотр. Одна проверка на сервере: зависимости
`writable_task` и `editable_guard` в `console/actions.py` на основе `protected.py`. Они стоят на
всех записях задач и правил — и у классического пульта (`/console/api/tasks/…/answer`,
`…/actions/{pause|resume|cancel|continue|snooze|wait_resolve}`, `/console/api/guards/{key}`,
`…/rollback`), и у Студии (`/console/api/studio/…`). Ответ — 403 с постоянной фразой, без
изменений; чтение (карточки, очередь, правила) работает как прежде.

## Хранение: `console_studio_items` (миграция 084)

`infra/migrations/084_console_studio_items.sql`, модель `ConsoleStudioItemRow` в
`vera_shared/db/models_console.py`: `kind VARCHAR(32)`, `id VARCHAR(128)`, `body JSONB`,
первичный ключ `(kind, id)`. Индексы — те, на которые опиралась Студия: время по виду
`(kind, body->>'at')` и уникальный `body->>'job_id'` у попыток. В тестах (SQLite) тип —
`JsonType`, индексов-выражений нет.

| kind | id | Что |
|---|---|---|
| `policy` | `agent_def_id` профиля E9 (`staff-atlas` …) | права сотрудника, `rev` |
| `plan` | ключ процесса (`morning`, `report`, `health`) | этапы с закреплёнными `version` и `policy`, расписание, `next` |
| `run` | uuid | снимок этапов, `index`, `state`, `jobs`, `events` |
| `attempt` | uuid билета | одна отправка Брокеру: агент, версия, `digest`, `status`, `job_id` |

Профили и их версии — в E9 (`agent_defs`) той же базы; связь — по `agent_def_id`. Ответы
моделей и данные источников в таблицу не пишутся: результат читается из Брокера по номеру.

### Транзакции

`state.atomic` — одна транзакция под одним замком: `pg_advisory_xact_lock` с ключом
`repo.LOCK_KEY` (заменяет `BEGIN IMMEDIATE` файла SQLite) плюс замок процесса. Внутри неё
строки читаются `SELECT … FOR UPDATE`; вложенный `atomic` присоединяется к внешнему. Так
резервирование дневного слота и создание попытки, срабатывание расписания и переходы запуска
не перемешиваются ни по агенту, ни по процессу, ни по запуску. Порядок списков — `body->>'at'`,
при равенстве секунд — по `id` (в SQLite был `rowid`).

Замок не держится через сеть: резерв попытки → коммит → запросы к Брокеру и источникам →
проверка прав только по БД → `POST /jobs` → условная запись. После любого ответа Брокера
запуск меняет `transition`: он перечитывает запуск под замком и пишет, только если состояние,
этап и `jobs` те же, что были до запроса. Поэтому согласование и остановка не затирают друг
друга, а остановка во время опроса задания остаётся остановкой. Попытка помечается
`accepted`/`error` только из `sending`.

### Поведение, сохранённое из r04

- Билет попытки уникален: повтор с тем же содержимым возвращает тот же `job_id`, с другим —
  409; запуск в `sending` дольше 3 минут помечается «Подтверждение потеряно» и **никогда не
  отправляется повторно** после перезапуска.
- Перед отправкой: агент включён, версия профиля и `rev` прав те же, что закреплены в процессе;
  передача результата разрешена правом `peers` отправителя; процесс не изменён. Модель берётся
  из каталога **до** этих проверок, между проверками и `POST /jobs` сети нет.
- Передаётся до 24 000 знаков предыдущего ответа (`HANDOFF_CHARS`).
- Согласование передачи — флажок `review` у этапа процесса, задаёт владелец.
- Сутки лимита — с полуночи по UTC+7 (`day_start`).

### Отличия от r04

- **Дневной лимит попыток выключен по умолчанию**: `Policy.limit` — `null` или 1…100. Значение 8
  в r04 было демонстрационным. С заданным лимитом счётчик работает как раньше (ошибки тоже
  считаются). Перенесённые из `staff.db` права сохраняют свои значения.
- Нет `studio_app.py`, своего входа, `/studio-sso`, `/console/` Студии и статики — это пульт.
- `seed.install` не существует и при старте ничего не ставит.
- Шаг процесса без закреплённых версий даёт 409 «пересохраните процесс», а не ошибку 500.

## Фоновый исполнитель и `CONSOLE_STUDIO_SCHEDULER`

`start_scheduler` запускается в lifespan дашборда всегда; каждые 8 с `tick`:

- `advance_runs` — всегда: отправляет этапы `queued`, опрашивает задания `running`, после
  согласования ведёт цепочку дальше, помечает зависшие (`sending` > 3 мин, `running` > 3 ч).
  Без него ручной процесс навсегда остался бы в очереди.
- `due` — только при `CONSOLE_STUDIO_SCHEDULER=1` (`schedule_enabled`, в compose по умолчанию
  `0`): создаёт запуски по времени. Пропущенный во время простоя дольше 10 минут запуск
  помечается и не отправляется; если прежний запуск этой версии ещё идёт — пропуск.

Один процесс дашборда — одно допущение r04 («single worker»). Второй процесс не отправит задание
дважды (билет и замок), но будет опрашивать Брокер вдвое чаще.

## Перенос из архивного staff.db

`scripts/import_studio_state.py` переносит **только** `policy` (ожидается 6) и `plan`
(ожидается 3). Запуски, попытки и события остаются в архиве. Скрипт выключает расписания
у новых и заменяемых процессов (`enabled=false`, `next=null`). У пропущенных процессов
настройки сохраняются. Отчёт отдельно перечисляет пропущенные процессы с включённым расписанием. Исходный файл не меняется: он с `-wal` и `-shm` копируется во
временный каталог. Запись с тем же видом и id в БД не заменяется, если её `rev` не меньше
архивного (`skipped: newer in DB`), поэтому повторный запуск безопасен.

1. Остановить контейнер Студии r04 (`vera-studio-r04`), если он ещё работает.
2. Бэкап БД (`scripts/vera-backup.sh`).
3. `scripts/apply_migration.sh infra/migrations/084_console_studio_items.sql`.
4. Сухой прогон (БД только читается, печатает счётчики и что будет вставлено или пропущено):

       docker compose run --rm --no-deps -v /var/www/vera3/scripts:/scripts \
           -v /opt/vera-studio/state:/import:ro dashboard \
           python /scripts/import_studio_state.py /import/staff.db

5. То же с `--apply`.
6. Включать расписания — в редакторе процесса и только вместе с `CONSOLE_STUDIO_SCHEDULER=1`.

Нет файла — `--from-seed` собирает права и процессы из `seed.ROLES` / `seed.FLOWS` (лимит
выключен). Перед записью из seed скрипт проверяет наличие всех шести профилей `staff-*` в E9,
включая сотрудников без этапов в процессах. Если кого-то нет, запись отменяется.
Этапы закрепляются на текущих версиях профилей.

## Проверки

`tests/unit/test_studio.py` (вход 401 и чужой Origin 403 на каждой записи, профили и версии,
граница Брокера, настройки и `scheduler_enabled`, задачи и правила подключённых проектов на обеих
группах путей — 403 без изменений, чтение 200, нет дублей маршрутов),
`test_studio_team.py` (цепочка с согласованием, 24 000 знаков, права и устаревший процесс,
лимит выключен по умолчанию и работает заданным, параллельные отправки, согласование против
остановки, остановка во время опроса задания, отзыв передачи во время запроса каталога,
расписание только с флагом, ручной запуск идёт без флага),
`test_studio_import.py` (сухой прогон и запись, только два вида, расписания выключены, повтор
не затирает более новое, seed), общий `studio_kit.py`. Брокер в тестах — подделка без сети.
