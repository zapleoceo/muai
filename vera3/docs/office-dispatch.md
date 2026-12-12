# Диспетчер Офиса v2 — раунды 0/5/10/15 с, тень и SLA (E1)

Статус: тень. Боевые оферы — E4. Контракт — [office-ports.md](./office-ports.md),
аренда экземпляров — [office-lease-identity.md](./office-lease-identity.md),
маршрутизация — поток SOL A (`office/routing`, PR #134).

## Режим `OFFICE_DISPATCH`

`dispatch_mode()` (`office/dispatch/mode.py`), env сервиса `bot-telegram`:

| Значение | Что происходит |
|---|---|
| `old` (по умолчанию) | работает только старый диспетчер (`bot_telegram.dispatcher`) |
| `shadow` | старый диспетчер работает как был; рядом теневой проход пишет `office_dispatch_shadow` |
| `new` | отказ старта `DispatchModeUnsupported` до E4 — без полурежима |

Неверное значение валит старт бота, а не каждый проход.

## Раунды

`office/dispatch/schedule.py`: офер №1 на 0 с, №2 на 5 с, №3 (или Dot) на 10 с,
№4 на 15 с — серверный исполнитель и уведомление. `due_rounds(start, now, recorded)`
возвращает наступившие и ещё не записанные раунды; `due_at(start, round)` — срок раунда.
Время передаётся явно; отсчёт — от `room_tasks.created_at`.

## Теневой проход

`shadow_pass(router)` (`office/dispatch/shadow.py`), `run_forever` — раз в секунду:

1. `shadow_repo.candidates` — задачи комнаты `main` за последние 30 мин в статусе
   `open`/`in_progress` без живой аренды исполнителя: свободные или у старого
   диспетчера (`vera`, тогда `legacy_holder='vera'`). `blocked`, `done`, `cancelled` и
   задачи у исполнителя не берутся.
2. `shadow_repo.offer_epoch` — эпоха оферов только для чтения: тень строк
   `office_task_dispatch` не создаёт (их пишет боевой диспетчер с E4); нет строки —
   стартовая эпоха 1. Поэтому при переходе на E4 в `office_task_dispatch` нет теневых
   строк, которые можно принять за живые оферы (room #8721).
3. Для каждого наступившего раунда — `Router.decide(RouteContext, now)` с пределом
   `ROUTER_TIMEOUT_S` (0,5 с); сбой — `reason=router_error`, превышение —
   `router_timeout`, хвост очереди не ждёт; затем
   `shadow_repo.record` в `office_dispatch_shadow` (`OfficeDispatchShadowRow`):
   раунд, `due_at`, `decided_at`, `reason`, `rule_version`, `executor_ids`, `legacy_holder`.

Ничего не назначается, аренды и сообщения не трогаются. Запись тени не даёт права
на accept: `office_accept` (E4) читает только `office_offers`/`office_task_dispatch`,
а не `office_dispatch_shadow`. Уникальность
`(room, task_id, offer_epoch, round)` делает запись идемпотентной: два прохода сразу
или проход после рестарта не дают дублей (`shadow_repo.recorded_rounds` — уже
записанные). Задержка тени видна как `decided_at - due_at`.

## Стык с маршрутизацией

Порт `Router` (`office/ports/router.py`): `decide(RouteContext(room, task_id, project,
task_type, offer_epoch), now) -> RouteOutcome(reason, rule_version, executor_ids)`.
Диспетчер не знает правил, пинов и триажа. Адаптер над `route()` SOL A подключается,
когда маршрутизация в master; до того бот запускает тень с `NoRouter`
(`reason=no_router`), и тень меряет моменты раундов. `task_type` до триажа —
`default`, и маршрутизируется он только явным версионированным правилом. Снимок
исполнителей — порт `ExecutorDirectory`; до реестра SOL B `EmptyDirectory`, и пустой
снимок даёт `none_eligible`, а не фиктивную готовность. Тень не создаёт боевую аренду и
уведомлений. Стык — room #8671, подтверждён Dot в #8686.

## SLA

Baseline п. 4: доля задач, захваченных исполнителем за ≤15 с, цель ≥90%.
`sla_report(latencies)` (`office/sla.py`) → `SlaReport`: задачи, захваченные, промахи,
доля в цели, p50/p90/p95/p99, `meets_target`. Незахваченная задача — промах.

`sla_window(since, until)` (`office/sla_service.py`) поверх
`sla_repo.capture_latencies`:
- `dispatch` — от `room_tasks.created_at` до первого `claimed`/`handoff_accept` не
  диспетчера (`vera`); claim диспетчера, ACK, progress и эскалация не считаются;
- `full` — от получения источником (`room_task_origin.created_at`, если задача
  пришла через intake).

Проект `Sandbox` из выборки исключён. До E4 это базовый замер старого пути
(`basis=legacy_claim`); с E4 захват — только успешный `office_accept`.

Ручной замер на сервере:

```
docker exec vera3-bot-telegram python -c "import asyncio,json;from datetime import timedelta;from vera_shared.timeutil import utc_naive_now as n;from vera_shared.office.sla_service import sla_window as w;print(json.dumps(asyncio.run(w(since=n()-timedelta(days=7),until=n())),default=str))"
```

## Таблицы (миграция 068)

- `office_task_dispatch` (`OfficeTaskDispatchRow`) — блок контракта e0-1 дословно.
- `office_dispatch_shadow` (`OfficeDispatchShadowRow`) — только тень; без FK на
  `office_executors` (реестр — SOL B).

Выкатка: бэкап → `apply_migration.sh 068_office_dispatch_shadow.sql` → мёрж → деплой с
`OFFICE_DISPATCH=old` → проверка → `OFFICE_DISPATCH=shadow` в `.env` и перезапуск
`bot-telegram`. Откат: `OFFICE_DISPATCH=old`; таблицы остаются.

## Тесты

`tests/integration/test_office_dispatch_shadow_pg.py` — конкурентные проходы,
«рестарт», окно и фильтры, SLA на Postgres. `tests/unit/test_office_v2_dispatch.py` —
расписание, режим, статистика, `NoRouter`.
