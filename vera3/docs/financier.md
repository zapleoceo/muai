# Агент «Финансист» (F8)

Часть F8 «Офиса с нуля» (T1 §17.3). Второй агент Офиса после Сервер-диспетчера: понимает операции
владельца и предлагает, к чему они относятся: платёж плана, чек, объяснение, новое обязательство.
Код — `services/dashboard/src/dashboard/console/financier/`, цикл `financier.loop()` в службе `vera3-finance`
(`python -m dashboard.console.finance.service`) рядом с синхронизацией Mono/Bybit.

**Финансист только предлагает.** Денежных фактов он сам не пишет: не закрывает платёж плана, не
связывает чек с операцией (`fin_tx_links`), не пишет объяснение (`fin_explanations`), не заводит
обязательство и не меняет Входящие. Всё найденное — строки `financier_suggestions`; применяет владелец.
Автозакрытие появится, только когда у обеих сторон будет независимый подтверждённый идентификатор
операции (как автосвязь чеков в D3), отдельной поставкой.

## Включение

| Переменная | По умолчанию | Что делает |
|---|---|---|
| `FINANCIER` | `off` | `on` — дневной разбор и ночной пересчёт работают и зовут модель. `off` и любое другое значение — цикл только ждёт: ничего не читает, не пишет, модель не зовётся (`flag.enabled`). |
| `FINANCIER_NIGHT_HOUR` | `3` | Час ночного пересчёта по Asia/Ho_Chi_Minh (`service.night_hour`). |

Модель — только через Брокер: `chat_async_via_broker(..., queue=None)` (`agent.broker_ask`), днём
`chat:fast`, ночью `chat:smart`. Очереди `agent.financier` и `agent.financier.deep` подставятся вместо
`queue=None` после решения владельца по `ROUTE_QUEUES`.

## Зависимости за адаптерами (только чтение)

Части приезжают в любом порядке. Каждая — за маленькой функцией; нет её таблицы или модуля на master —
адаптер возвращает `Unavailable(часть)` с причиной `not available yet`. Прогон тогда пишется со статусом
`partial` и списком `missing`.

| Часть | Что берём | Адаптеры |
|---|---|---|
| F1 (094) | проводки личного контура, остатки, курс | `deps_ledger.transactions`, `balances`, `fx_rate` |
| V2 (098) + D3 (#328) | чеки-кандидаты из `event_money` | `deps.money_near`: только видимые события (`not_hidden_sql`), без чека, уже связанного с другой операцией (`fin_tx_links.kind='receipt'`, D3 или владелец), и без пары, отклонённой владельцем (`receipt_rejected`) |
| F7 (101, #311) | обязательства и план платежей | `deps_plan.obligations`, `open_plan`, `rebuild_plan` (просрочку отмечает сам F7) |
| F5 шаг 1 (#312) | правила объяснений `explain_rules.explain` | `deps_plan.rule_explanation`: правило владельца первым, затем подтверждённый перевод |
| F5 шаг 2 (#322, 106) | правила владельца `fin_explain_rules`, готовые объяснения `fin_explanations` | `deps_plan.owner_rules`; без шага 2 — правил нет, объяснение по правилу не находится |
| H2 (104, feat/h2-*) | широкий промпт `agent_runtime.prompt` | `deps.prompt_runtime`; без H2 `agent.build_messages` держит тот же порядок блоков |
| V1 | `/context/transaction`, `/context/event` brain-search | `deps_io.vera_post`, `vera_configured` (нужен `INTERNAL_SECRET`) |
| D1 | финансовые входящие `reaction=to_finance` | `deps_io.finance_inbox` (по курсору id), `inbox_count`; `inbox_items` — копия KV, Финансист её не пишет |

Общие помощники: `deps.has_table`, `module`, `naive`, `rows`. Личный контур — `refs` из
`dashboard.console.finance.scope.confirmed_refs`; чужие счета не читаются.

## Предложения и память

`suggestions.suggest(kind, key, payload, tx_id=…, target_id=…)` — виды `plan_paid`, `event_link`,
`explanation`, `obligation`, `question`. (kind, key) уникальны навсегда: повтор ничего не добавляет, а
отклонённое владельцем (`suggestions.reject`) не создаётся снова. Частичные индексы: одна операция — не
больше одного платежа плана, один платёж — не больше одной операции, один чек — не больше одной операции.
`suggestions.open_list`, `count`.

Память о разобранном — `financier_seen`: `suggestions.seen`, `remember`, `settled`, `fingerprint`.
Операция и входящее разбираются один раз на один вход (сама операция плюс кандидаты платежа и чека);
модель зовётся снова, только если появился новый кандидат. Сбой — попытка записана; после
`MAX_ATTEMPTS` курсор идёт дальше, одна операция не держит голову очереди.

## Инструменты модели

`tools.TOOLS` — `Tool` с именем, описанием и параметрами; `tools.catalog` отдаёт их модели,
`tools.call(name, args, Ctx)` выполняет (`tools.plain` — ответ в JSON; ошибка — только тип исключения).
Чтение: `tx.search`, `tx.get`, `balances.get`, `fx.rate`, `vera.money_near`, `vera.context_transaction`,
`vera.context_event`, `vera.entity` (пока недоступен — H1), `obligation.find`, `plan.open`, `forecast.compute`
(`forecast.compute` — приход, расход и сальдо по валютам плюс итог в USD).
Предложения: `suggest.plan_paid`, `suggest.link_event`, `suggest.explanation`, `suggest.obligation`,
`owner.ask`. Контур проверяется в момент записи предложения (`OutOfScope`): операция — из `refs`, платёж —
из открытого плана, событие — из кандидатов `money_near` этой операции. Объяснение не предлагается, если
операцию уже объясняет правило владельца или F5.

Цикл модели — `agent.run`: ответ JSON `{"tool", "args"}` или `{"done"}`, не больше `MAX_STEPS` шагов;
результат — `AgentResult`.

## Дневной разбор и ночной пересчёт

`review.review_tx` — одна операция: объяснение по F5 → кандидат платежа плана (`matching.plan_item_for`:
направление, валюта, сумма — точная или ±15% у оценки, окно ±7 дней; `matching.direction`) → кандидат
чека (ровно одно событие) → модель, если операция осталась неизвестной. `review.tx_print` — отпечаток операции.

- `passes.daily_pass` — новые операции после курсора (`runs.last_value`) и входящие `to_finance` по своему
  курсору (`inbox_cursor`), каждое один раз.
- `passes.nightly_pass` — операции за сутки, пересборка плана по каждому обязательству (F7), прогноз на
  30 дней в USD, короткая сводка.
- `service.tick` / `service.loop` — дневной разбор каждые 5 минут, ночной раз в сутки в тихий час.
  Упавший прогон пишется со статусом `error` и видом ошибки.

## Журнал, карточка, API

Миграция `108_financier_runs.sql`: `financier_runs`, `financier_suggestions`, `financier_seen`
(`tables.py`). Откат — `rollback/108_financier_runs.down.sql`: строки не теряются, таблицы с данными
уезжают в схему `rollback_108`. Без 108 ничего не пишется, карточка показывает «нет данных».
`runs.record` пишет итог прогона, `runs.recent` читает.

- `GET /console/api/finance/financier` (`api.get_financier`) — `card.financier_card` → `FinancierCard`:
  включён ли, жив ли (последний прогон не старше 15 минут), модель, очередь финансовых входящих,
  открытые предложения, время и итог последнего ночного пересчёта (предложено, заведено, неизвестных),
  ошибки (`FinancierError`) и `card.dependencies`. Экран «Агенты» (A3, #306) подключает её второй карточкой.
- `GET /console/api/finance/financier/suggestions` (`api.get_suggestions`) — открытые предложения.
- `POST /console/api/finance/financier/suggestions/{id}/reject` (`api.reject_suggestion`) — отказ владельца.

Тесты: `tests/unit/test_financier_matching.py`, `test_financier_deps.py`, `test_financier_suggestions.py`,
`test_financier_tools.py`, `test_financier_passes.py`, `test_financier_card.py`; PostgreSQL —
`tests/integration/test_financier_runs_migration_pg.py`.
