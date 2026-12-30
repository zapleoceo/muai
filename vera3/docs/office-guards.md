# Офис v2 — ограничители (E7, policy)

Ограничитель — рекомендательное правило, которое исполнитель спрашивает **до** внешнего
эффекта (выкат, пуш, удаление, платёж, отправка). У каждого — режим:

| Режим | Что делает |
|---|---|
| `off` | правило не вычисляется, журнал пуст |
| `observe` | **по умолчанию**: не блокирует, пишет в журнал «здесь бы сработал» |
| `enforce` | блокирует (`allowed=false`) и пишет в журнал — **только у правила с доверенным адаптером** |

**Пока все правила — только observe** (ревью Dot #8687). `office_guard_check` — добровольный
вопрос исполнителя: запрет, который можно не спросить, — не защита. Поэтому `enforce`
включается лишь у правила с `enforceable=True` в каталоге — когда сервер сам видит действие и
его состояние через доверенный адаптер (например, деплой-обёртка или хаб). Сейчас таких правил
нет: `set_guard_mode(..., "enforce")` → `InvalidChange` (422), а строка `enforce`, записанная
в БД в обход настроек, вычисляется как `observe`.

Решения (baseline v1 п. 7, room #8615/#8616):

- Все ограничители поставляются в `observe`; включает Дима сам в пульте, по одному, после
  отчёта срабатываний. Новый ключ каталога без строки в БД — тоже `observe`, никогда не
  `enforce`.
- «Выключено» касается только этих новых правил. Аутентификация, ACL, fencing/аренда,
  проверка вебхуков и все существующие прод-проверки в каталог **не входят**, поэтому
  выключить их отсюда нельзя: ключ вне каталога — `UnknownGuard` (404 в API).
- Сообщения от имени Димы (СимДима) не ограничиваются ни в каком режиме: действие с
  `as_owner=True` проходит без вычисления правил и без записи в журнал. Исключение узкое
  (Dot #8687): только вид `send_message` (`OWNER_VOICE_KIND`; иначе `InvalidAction`) и только от
  принципалов `OFFICE_OWNER_VOICE_PRINCIPALS` (env vera3-mcp, по умолчанию `sim`).
- Промты агентов ограничений не содержат: политика живёт в коде сервера.

## Каталог

`shared/vera_shared/office/policy/catalog.py` — `CATALOG` из `GuardSpec(key, title, why,
check, enforceable)`; `guard_spec(key)` находит запись или бросает `UnknownGuard`. Правила — чистые
функции в `policy/rules.py` (действие → причина или `None`):

| Ключ | Функция | Срабатывает |
|---|---|---|
| `backup_before_delete` | `backup_before_delete` | `db_delete`/`db_drop`/`file_delete`/`volume_delete` без `backup_age_s` или старше 24 ч |
| `protected_branch` | `protected_branch` | `git_push` с `force=true` или `branch_delete` для `master`/`main` |
| `sim_live_call_deploy` | `sim_live_call_deploy` | `deploy` проекта SIM при `live_call` или `live_send` (признак S2 из SIM) |
| `money_and_secrets` | `money_and_secrets` | `secret_read`, `credential_change`; платежи с 31.12.2026 подтверждения не требуют, ключ прежний |
| `untrusted_source_effect` | `untrusted_source_effect` | любой внешний эффект при `trust_class=external` |
| `task_janitor` | `server_side_only` | никогда на действия исполнителя: это режим серверного прохода «сторож карточек» ([office-janitor.md](./office-janitor.md)) |

`GuardSpec.server_side = True` есть только у `task_janitor`; `evaluate` такие записи
пропускает, а `ACTION_GUARD_KEYS` — ключи без них (их сидит миграция 070; `task_janitor`
появляется через `ensure_guards` при первом чтении). Он же — единственный `enforceable`:
его «действие» совершает сам сервер, и даже в enforce он только ставит ожидание, возвращает
в пул и пишет предложение закрыть — ничего не закрывает.

Причина срабатывания показывается Диме в пульте, поэтому она короткая и по-русски
(«чтение секрета — только руками владельца», «force-push в master», «бэкапу 25 ч — старше суток»). Без `backup_age_s` — «бэкап не подтверждён» (неизвестность
не доказывает отсутствие копии); от 24 ч до 25 ч — просто «бэкап старше суток», без округлённых «24 ч».
Вид действия в причине — подпись из `KIND_LABELS` в `rules.py`, а не машинный ключ; тест требует
подпись для каждого из `ACTION_KINDS` и проверяет, что причина ≤60 символов и без ключа действия.

Обычный пуш и деплой не ограничиваются: «всё, что можно без Димы (пуш, мёрж, деплой) —
без вопросов» (#8597 п. 7). Добавить ограничитель = функция в `rules.py` + строка в
`CATALOG` + случаи «сработал бы / не сработал бы» в `tests/unit/test_office_guard_rules.py`
(тест требует их для каждого ключа).

## Решение

`policy/action.py`: `GuardAction(kind, actor, room, task_id, as_owner, facts)` — вид
действия из `ACTION_KINDS` (проверяется при создании, иначе `InvalidAction`).
`GuardFacts` — **закрытый типизированный** набор признаков (Dot #8691): `project`,
`branch` (короткие имена), `force`, `live_call`, `live_send` (bool), `backup_age_s` (int ≥ 0),
`trust_class` (`owner|agent|service|external`). `GuardFacts.parse` отвергает неизвестные ключи
и неверные типы; в журнал пишется только `journal()` — заданные поля. `GuardHit(guard_key,
mode, reason)`. `Decision(allowed, hits)`, `blocked_by` — ключи в `enforce`.

`policy/evaluate.py`: `evaluate(action, modes)` — чистая функция, без БД и часов.

`policy/service.py`: `check_action(action)` читает режимы (`load_modes`) и пишет
срабатывания в `office_guard_hits` (`would_block=true`, `data = {reason, facts}`, где facts —
только типизированные признаки). Ошибка БД не
глотается: исполнитель получает ошибку инструмента.

## Настройки: версия, кто, что, почему, откат

`policy/settings.py` (для пульта):

- `list_guards()` — каталог + текущий режим, `enforceable`, версия, `changed_by`, `reason`,
  `updated_at`.
- `set_guard_mode(key, mode, expected_version, changed_by, reason)` — optimistic lock:
  устаревшая версия → `GuardVersionConflict` (409 с `current_version`). Пустая причина,
  неизвестный режим, пустой автор → `InvalidChange` (422).
- `rollback_guard(key, to_version, …)` — откат = **новая** версия с режимом версии
  `to_version` и `rollback_of=to_version`; история не переписывается.
- `guard_history(key)` — журнал версий; `list_guard_hits(key, since, limit, before_id)` — журнал
  срабатываний (≤200 строк за запрос).

SQL — `policy/repository.py`: `ensure_guards` (досоздаёт ключи каталога в `observe` v1,
гонку решает PK), `guard_rows`, `guard_for_update`, `insert_hits`, `apply_change`,
`change_at`, `changes`, `hits`.

## Таблицы (миграция 070)

`infra/migrations/070_office_guards.sql`, модели `db/models_office_guards.py`:

- `office_guards` (`OfficeGuardRow`) и `office_guard_hits` (`OfficeGuardHitRow`) —
  дословно из DDL контракта E0 (`office_v2_e0_contract.sql`, PR #132).
- `office_guard_changes` (`OfficeGuardChangeRow`) — **добавлено E7**: append-only журнал
  версий (`version, mode, prev_mode, changed_by, reason, rollback_of, at`),
  `UNIQUE (guard_key, version)`. Без него из одной строки `office_guards` нельзя
  восстановить прежний режим для отката.
- Сид: пять ключей каталога в `observe`, версия 1, `changed_by=system`.

Миграция только добавляет и не зависит от 067: E7 выкатывается schema-first независимо
от E0. Порядок: бэкап → 070 → проверка схемы → код.

## Интерфейсы

**MCP (vera-room):** `office_guard_check(action, project, branch, force, backup_age_s,
live_call, live_send, trust_class, task_id, room, as_owner)` — признаки отдельными
типизированными параметрами;
`services/mcp/src/vera_mcp/office_guard_tool.py`. Актор — аутентифицированный агент
комнаты, не параметр; `owner_voice_principals()` читает `OFFICE_OWNER_VOICE_PRINCIPALS`.
Ответ: `{allowed, blocked_by, hits: [{guard_key, mode, reason}]}`. Пока все правила в
observe, `allowed` всегда `true`.

**Пульт (dashboard, только владелец, JSON, `Cache-Control: private, no-store`)** —
`services/dashboard/src/dashboard/office_guards_routes.py`:

| Метод | Путь | Ручка |
|---|---|---|
| GET | `/office/guards` | `office_guards` |
| GET | `/office/guards/hits?guard_key=&since=&limit=` | `office_guard_hits` |
| GET | `/office/guards/{key}/history` | `office_guard_history` |
| POST | `/office/guards/{key}` `{mode, expected_version, reason}` | `office_guard_set` |
| POST | `/office/guards/{key}/rollback` `{to_version, expected_version, reason}` | `office_guard_rollback` |

POST — `owner_post_gate` (сессия владельца + same-origin), `changed_by = "owner"`.

## Тесты

- `tests/unit/test_office_guard_rules.py` — «сработал бы / не сработал бы» на каждый ключ,
  закрытые типизированные признаки, режимы, enforce только у `enforceable`, `as_owner` только
  для `send_message`, отсутствие auth/ACL в каталоге.
- `tests/unit/test_office_guard_settings.py` — журнал, версии, конфликт, откат (SQLite).
- `tests/unit/test_office_guard_api.py` — пульт (401/403/404/409/422) и MCP-инструмент.
- `tests/integration/test_office_guards_pg.py` — миграция 070 на Postgres: идемпотентна,
  сид в observe, CHECK режима, уникальность версии, FK срабатываний.
