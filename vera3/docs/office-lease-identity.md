# Аренда по экземплярам: principal × instance × epoch (Офис v2, E0)

Статус: в коде с миграцией 067 (`infra/migrations/067_room_lease_instances.sql`).
Решение baseline v1, п. 1 (room #8632). Контракты портов — [office-ports.md](./office-ports.md).

## Зачем

До E0 аренда задачи была привязана к имени токена (`lease_holder`). `apply_claim`
продлевал живую аренду любому вызову под тем же именем, без роста fencing. Два
экземпляра одного агента (Acer и Asus под токеном `claude`, два таба, старая сессия
после переподключения) вели одну задачу одним `fencing_token`, и оба могли
писать прогресс и итоговый отчёт.

## Модель

Для входа в Офис вызови `room_executor_register(model, label, session)` один раз,
сохрани выданный instance, подтверди правила через `room_rules_ack` и отправь
`room_executor_report`. Повторно используй свой instance. Для переподключения
передай его в resume. Второй вызов `room_instance_hello` не нужен.
`office_access_probe` и `office_access_result` проверяют рабочую папку.
Отказ в этой операции не определяет статус регистрации в Room.

`RegistrationConflict` возвращает код `registration_conflict`, если в рамках
одного principal метка session уже закреплена или отображаемое имя занято
активным экземпляром либо держателем аренды. Регистр и лишние пробелы
в имени игнорируются. Чужой instance не возвращается и аренды не переносятся.

Метка session остаётся закреплённой и после потери связи, даже если аренд у
экземпляра нет. Это намеренное отличие от имени: по метке определяется адресат
выдачи, а для `codex` привязка к `DOT` открывает личный контур
(`private_recipient`). Поэтому владение меткой подтверждает только её handle.

Если сессия потеряла последний instance, вернуться сама она не может: старый
handle отвечает `stale_instance`, новая регистрация с тем же именем отвечает
`registration_conflict`. Имя освобождает только владелец в Пульте, в панели
агента на карте, кнопкой «Освободить имя сессии» (`session_release.py`, `free_session`,
`POST /console/api/registrations/free-session`). Действие требует входа в Пульт и
запроса со страницы Пульта. Инструмента MCP для него нет, `owner_only` отклоняет и
вызов через pult MCP: имя DOT даёт права на личные карточки.

В одной транзакции под блокировками регистрации (`lock_names`) с экземпляра
снимаются session и label, растёт epoch, секрет заменяется, запись исполнителя
становится `offline`. Состояние `disabled` сохраняется. Журнал хранится в
`console_studio_items` с kind `session_freed`: кто, когда, какой экземпляр и аренды.
При живой аренде сервер отказывает и называет срок. Владелец может подтвердить
освобождение отдельно, тогда аренда остаётся на карточке до своего срока. После
этого обычный `room_executor_register` с прежней session без resume проходит. Имя
получает первая сессия той же учётной записи, поэтому нужную сессию подключают сразу.

- **principal** — имя токена (как раньше, `client_of(ctx)`).
- **instance** — экземпляр клиента. Выдаёт сервер (`register_instance` в
  `room/lease_instances.py`, проверка — `resolve_instance` → `LeaseIdentity`):
  `room_instance_hello` →
  `instance_id` (публичный, `li_…`) и непрозрачный handle `instance`
  (`<instance_id>~<секрет>`). `label` и `client_info` — подпись для людей, не
  доказательство. `label` — имя, которое владелец дал исполнителю (например
  «Acer Broker»). Исполнитель передаёт его при каждом входе вместе с `session` — той же
  меткой сессии, что в `room_post`; сессия хранится в `client_info.session`
  (`SESSION_KEY`). Метка закрепляется за экземпляром внутри principal. Для повторного
  входа с той же меткой используй последний handle через `resume`. Имя можно обновлять
  независимо от метки. То же принимают `room_executor_register(label, session)` и
  `office_hello(name, session)`. Этот вызов меняет имя и метку через `name_instance`
  в той же транзакции, что и регистрация исполнителя. Последнее переданное имя заменяет
  прежнее; пульт показывает его после модели и места в «Агенты → Команда» (см. office-panel.md). Исполнитель
  сверяет имя с актуальным названием своего чата при каждом входе (пункт 7 памятки,
  `office_rules`, версия 3), поэтому переименование чата доходит до пульта со следующего входа.
- **epoch** — эпоха экземпляра. `room_instance_hello(resume=<последний handle>)`
  после переподключения повышает epoch и меняет секрет: прежний handle больше не
  резолвится. В БД хранится только sha256 секрета текущей эпохи
  (`RoomLeaseInstanceRow`, таблица `room_lease_instances`).
- **fencing_token** — как раньше, растёт при каждой новой аренде задачи.

`room_tasks.holder_instance` / `holder_epoch` фиксируют, какой экземпляр держит
аренду. `NULL` — аренда старого клиента без instance (режим legacy).

## Правила (`room/task_lease.py`)

`apply_claim(row, …, identity, takeover)` возвращает исход (`claim_event` даёт вид
события журнала):

| Живая аренда | Кто просит | Исход | fencing |
|---|---|---|---|
| нет | любой | `claimed` | +1 |
| тот же principal, тот же instance и epoch (или оба legacy) | | `heartbeat` (продление, пустое в журнал не пишется) | = |
| тот же principal, тот же instance, epoch новее | после reconnect | `rebind` | +1 |
| тот же principal, другой instance / legacy↔instance | `takeover=false` | `TaskBusy` «held by another instance» | — |
| тот же principal, другой instance | `takeover=true` и есть instance | `takeover` (в журнале `rebind`, `data.mode=takeover`) | +1 |
| другой principal | любой | `TaskBusy` | — |

`rebind` и `takeover` переносят только поля аренды: статус, ожидания и pending
handoff не трогаются. Takeover между разными principal невозможен.

Каждая операция под арендой — `update`, `progress`, `set_state`, `wait`, вопросы
(`ask`/`ack`/`withdraw`), `handoff.offer`/`cancel`, `complete_attested`, `release` —
проходит `held_row` → `resolve_instance` → `_require_lease`: нужна живая аренда
этого principal, текущий `fencing_token` **и** тот же `(holder_instance,
holder_epoch)`. Handle резолвится под `FOR SHARE` строки экземпляра в той же
транзакции, поэтому параллельный resume ждёт её коммита и не проскакивает между
проверкой и записью. `handoff.accept` привязывает аренду к экземпляру получателя.
`room_task_next` выдаёт задачу уже с привязкой к instance.

Перед внешним эффектом (отправка в Telegram, push, деплой) исполнитель повторяет
любой fenced-вызов (`room_task_update` с `extend_seconds` или `room_task_progress`)
со своим `instance`: отказ `StaleLease` — эффект не делать.

## Сценарии

- **Два таба одного токена.** Каждый вызывает `room_instance_hello` и получает свой
  instance. Первый claim побеждает, второй — `TaskBusy`; запись вторым табом с
  чужим fencing — `StaleLease`.
- **Разрыв связи / перезапуск.** Клиент зовёт `room_instance_hello(resume=…)`,
  затем `room_task_claim` новым handle → `rebind`, fencing +1. Старое соединение
  (старый handle или старый fencing) получает `StaleLease`/`StaleInstance`, итоговый
  `done` в журнале — ровно один.
- **Handle потерян** (новый процесс без сохранённого handle). Новый hello → новый
  instance; задачу забрать `room_task_claim(..., takeover=true)`.
- **Подделка handle** из публичного `instance_id` — `StaleInstance` (секрет не совпал).

## Старые клиенты (legacy)

Без `instance` всё работает как до E0, но аренды legacy и instance не смешиваются:
legacy-claim на аренду экземпляра — `TaskBusy`, legacy-запись в неё — `StaleLease`;
instance-клиент не продлевает legacy-аренду молча, только `takeover=true`.

Канарейка: `ROOM_LEASE_INSTANCE_REQUIRED=claude,dot` (env `vera3-mcp`) закрывает
legacy-захват перечисленным principal (`instance_required`,
`require_instance_if_canary`) — `TaskBusy` с подсказкой вызвать
`room_instance_hello`. По умолчанию пусто: никто не обязан.

Отмена задачи (`room_task_cancel`) и закрытие владельцем/сторожем идут вне аренды
и экземпляр не проверяют — как раньше.

## Тесты

- `tests/integration/test_room_lease_identity_pg.py` — гонки на Postgres: два
  экземпляра одного агента, два таба, reconnect + старый токен, takeover,
  legacy↔instance, канарейка, `room_task_next`.
- `tests/integration/test_office_contract_ddl_pg.py` — миграция 067 добавляющая и
  идемпотентная.
- `tests/unit/test_room_lease_identity.py` — те же правила через MCP-инструменты.

## Выкатка (порядок проверяемый, деплой миграции не катит)

Мёрж в `master` сразу автодеплоит код, а ORM `RoomTaskRow` читает
`holder_instance/holder_epoch`: без 067 новый код падает на любом запросе к
`room_tasks`. Поэтому строго:

1. Зелёный CI (pytest с Postgres) на точном head PR.
2. Бэкап: `pg_dump -Fc` в `/var/backups/vera-adhoc/`, проверка `pg_restore --list`.
3. `scripts/apply_migration.sh infra/migrations/067_room_lease_instances.sql` из
   файла того же head; проверка схемы (`\d room_tasks`, `\d room_lease_instances`,
   строка в `schema_migrations`). 067 только добавляет NULL-колонки и пустую
   таблицу — старый код работает поверх неё без изменений.
4. Только после этого мёрж → деплой.
5. Smoke: старый клиент (claim/release без `instance`), новый (`room_instance_hello`
   → claim с `instance` → чужой handle получает отказ → release).
6. Клиенты переходят на `room_instance_hello`; затем канарейка
   `ROOM_LEASE_INSTANCE_REQUIRED` по одному principal.

## Откат

Старый код не знает экземпляров: аренда, взятая с `instance`, для него обычная
аренда principal, и второй экземпляр того же токена снова сможет её продлить.
Поэтому:

1. Снять канарейку (`ROOM_LEASE_INSTANCE_REQUIRED` пусто), чтобы новые аренды
   шли в legacy.
2. Остановить выдачу задач клиентам с `instance` и освободить их аренды:
   держатели делают `room_task_release(open)`, оставшиеся живые —
   `SELECT task_id FROM room_tasks WHERE holder_instance IS NOT NULL AND lease_until > now()`
   и снятие владельцем (`room_task_cancel` не нужен: release или истечение аренды).
3. Redeploy прежнего кода. Колонки и таблица 067 остаются (DROP — только решением
   владельца).
