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

- **principal** — имя токена (как раньше, `client_of(ctx)`).
- **instance** — экземпляр клиента. Выдаёт сервер (`register_instance` в
  `room/lease_instances.py`, проверка — `resolve_instance` → `LeaseIdentity`):
  `room_instance_hello` →
  `instance_id` (публичный, `li_…`) и непрозрачный handle `instance`
  (`<instance_id>~<секрет>`). `label` и `client_info` — подпись для людей, не
  доказательство.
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
| тот же principal, тот же instance и epoch (или оба legacy) | | `heartbeat` (продление) | = |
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

## Выкатка

1. Бэкап БД, затем `scripts/apply_migration.sh 067_room_lease_instances.sql`
   (колонки без DEFAULT и новая таблица: без перезаписи `room_tasks`).
2. Деплой кода. Старые клиенты продолжают в legacy.
3. Клиенты переходят на `room_instance_hello`; затем канарейка
   `ROOM_LEASE_INSTANCE_REQUIRED` по одному principal.

Откат — redeploy прежнего кода: он не читает новые колонки, аренды с instance для
него обычные аренды principal.
