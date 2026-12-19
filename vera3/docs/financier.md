# Агент «Финансист» (F8)

Часть F8 «Офиса с нуля» (T1 §17.3). Второй агент Офиса после Сервер-диспетчера: понимает операции
владельца, привязывает их к обязательствам и платежам плана, ведёт ленту «Я должен» / «Мне должны».
Код — `services/dashboard/src/dashboard/console/financier/`, живёт в службе `vera3-finance`
(`python -m dashboard.console.finance.service`, цикл `financier.loop()` рядом с синхронизацией Mono/Bybit).

## Включение

| Переменная | По умолчанию | Что делает |
|---|---|---|
| `FINANCIER` | `off` | `on` — дневной разбор и ночной пересчёт работают и зовут модель. `off` и любое другое значение — цикл только ждёт: ничего не читает, не пишет, модель не зовётся (`flag.enabled`). |
| `FINANCIER_NIGHT_HOUR` | `3` | Час ночного пересчёта по Asia/Ho_Chi_Minh (`service.night_hour`). |

Модель — только через Брокер: `chat_async_via_broker(..., queue=None)` (`agent.broker_ask`), днём
`chat:fast`, ночью `chat:smart`. Очереди `agent.financier` и `agent.financier.deep` подставятся вместо
`queue=None` после решения владельца по `ROUTE_QUEUES`.

## Зависимости за адаптерами

Части приезжают в любом порядке. Каждая — за маленькой функцией; нет её таблицы или модуля на master —
адаптер возвращает `Unavailable(часть)` с причиной `not available yet`, а не падает и не выдумывает.
Прогон при этом записывается со статусом `partial` и списком `missing`.

| Часть | Что берём | Адаптеры |
|---|---|---|
| F1 (094) | проводки личного контура, остатки, связи с событиями, курс | `deps_ledger.transactions`, `balances`, `link_event` (в `fin_tx_links`), `fx_rate` |
| V2 (098) | `event_money` — суммы в переписке и чеках | `deps.money_near` |
| F7 (101, #311) | обязательства и план платежей | `deps_plan.obligations`, `open_plan`, `rebuild_plan`, `mark_paid`, `upsert_obligation`, `mark_overdue` |
| F5 (106, #312) | правила и объяснения операций | `deps_plan.run_rules`, `explanation_of`, `save_explanation` |
| H2 (104, feat/h2-*) | широкий промпт `agent_runtime.prompt` | `deps.prompt_runtime`; без H2 `agent.build_messages` держит тот же порядок блоков |
| V1 | `/context/transaction`, `/context/event` brain-search | `deps_io.vera_post`, `vera_configured` (нужен `INTERNAL_SECRET`) |
| D1 | финансовые входящие `reaction=to_finance` | `deps_io.finance_inbox`, `inbox_count`, `inbox_close` |

Общие помощники: `deps.has_table`, `module`, `naive`, `rows`. Личный контур — `refs` из
`dashboard.console.finance.scope.confirmed_refs`, чужие счета не читаются.

## Инструменты

`tools.TOOLS` — `Tool` с именем, описанием и параметрами; `tools.catalog` отдаёт их модели,
`tools.call(name, args, Ctx)` выполняет (ответ приводит к JSON `tools.plain`). Набор из T1 §17.3:
`tx.search`, `tx.get`, `balances.get`, `fx.rate`, `vera.money_near`, `vera.context_transaction`,
`vera.context_event`, `vera.entity` (пока недоступен — H1), `obligation.find`, `obligation.upsert`,
`plan.rebuild`, `plan.mark_paid`, `tx.explain`, `tx.link_event`, `forecast.compute`
(`forecast.compute` — приход, расход и сальдо по валютам плюс итог в USD), `inbox.close`, `inbox.note`,
`owner.ask` (операция помечается `needs_owner`, новых подтверждений нет).

Цикл модели — `agent.run`: модель отвечает JSON `{"tool", "args"}` или `{"done"}`, не больше
`MAX_STEPS` шагов; результат — `AgentResult`.

## Дневной разбор и ночной пересчёт

`review.review_tx` — одна операция: платёж плана (`matching.plan_item_for`, только однозначное совпадение
по направлению, валюте, сумме и окну ±7 дней; `matching.direction`), затем событие с той же суммой
(одно — связь `money`), затем объяснение (F5 или «платёж по плану»), и только если операция осталась
неизвестной — модель.

- `passes.daily_pass` — новые операции после курсора (`runs.daily_cursor`) и входящие `to_finance`;
  входящее закрывается, если операция объяснена или закрыла платёж, иначе получает заметку.
- `passes.nightly_pass` — операции за сутки, пересборка плана по каждому обязательству, просрочка
  (только строки правила, правка владельца не трогается), прогноз на 30 дней в USD, короткая сводка.
- `service.tick` / `service.loop` — дневной разбор каждые 5 минут, ночной раз в сутки в тихий час.
  Упавший прогон записывается со статусом `error` и видом ошибки.

Повтор ничего не дублирует: `mark_paid`, `link_event`, `save_explanation`, `upsert_obligation` идемпотентны.

## Журнал и карточка

Миграция `108_financier_runs.sql` (откат — `rollback/108_financier_runs.down.sql`, строки не теряются:
таблица с данными уезжает в схему `rollback_108`). `runs.record` пишет итог прогона (`kind`, `status`,
`summary`, `model`, `error_kind`), `runs.recent` читает. Без 108 запись не делается, а карточка
показывает «нет данных».

`GET /console/api/finance/financier` (`api.get_financier`) — `card.financier_card` → `FinancierCard`:
включён ли, жив ли (последний прогон не старше 15 минут), модель, очередь финансовых входящих, время и
итог последнего ночного пересчёта (привязано, заведено, неизвестных), ошибки (`FinancierError`) и
`card.dependencies` — какие из частей уже на месте. Экран «Агенты» (A3, #306) подключает её второй карточкой.

Тесты: `tests/unit/test_financier_matching.py`, `test_financier_deps.py`, `test_financier_tools.py`,
`test_financier_passes.py`, `test_financier_card.py`; PostgreSQL —
`tests/integration/test_financier_runs_migration_pg.py`.
