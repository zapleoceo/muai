# Агент «Финансист» (F8)

Часть F8 «Офиса с нуля» (T1 §17.3). Второй агент Офиса после Сервер-диспетчера: понимает операции
владельца и предлагает, к чему они относятся: платёж плана, чек, объяснение, новое обязательство.
Код — `services/dashboard/src/dashboard/console/financier/`, цикл `financier.loop()` в службе `vera3-finance`
(`python -m dashboard.console.finance.service`) рядом с синхронизацией Mono/Bybit.

Финансист исключает проектные письма по адресу из `VERANDA_PAYMENT_MAILBOX`.
Условие `personal_event_sql` проверяет аккаунт и адресные поля письма до отбора чеков
и чтения существующих привязок. Та же проверка действует для счётчика, первого разбора
и повторных попыток по `to_finance`. У входящего без связанного события проверяется
аккаунт Gmail в самой записи. Отдельный цикл F5 использует банковские данные и правила.

**Финансист только предлагает.** Денежных фактов он сам не пишет: не закрывает платёж плана, не
связывает чек с операцией (`fin_tx_links`), не пишет объяснение (`fin_explanations`), не заводит
обязательство и не меняет Входящие. Предложения по проводкам хранятся в `financier_suggestions`. Их применяет владелец.
Автозакрытие появится, только когда у обеих сторон будет независимый подтверждённый идентификатор
операции (как автосвязь чеков в D3), отдельной поставкой.

## Включение

| Переменная | По умолчанию | Что делает |
|---|---|---|
| `FINANCIER` | `off` | `on` — дневной разбор и ночной пересчёт работают и зовут модель. `off` и любое другое значение — цикл только ждёт: ничего не читает, не пишет, модель не зовётся (`flag.enabled`). |
| `FINANCIER_NIGHT_HOUR` | `3` | Час ночного пересчёта по Asia/Ho_Chi_Minh (`service.night_hour`). |

`broker_ask` использует действующую очередь Брокера `agent.office` и общий бюджет Веры (#13627, #13630).
Провайдеров и модели выбирает активная цепочка. Отказ очереди фиксируется в журнале прохода.
Пустой или некорректный ответ оставляет операцию для повторной обработки. Ранее подтверждённый результат
не теряется при ошибке повторного разбора после появления новых сведений.
Compose передаёт флаг в `dashboard` и `finance`, а `finance` использует существующие `BROKER_URL` и
`BROKER_PROJECT_KEY`. Перед включением нужны применённая 108, доступный `agent.office` и запущенный сервис
`finance` в штатном режиме `FINANCE_SYNC=service`.

## Финансовые события без проводки

`event_review.review_events` читает через `event_queue.handoffs` подтверждённые передачи
`event / to_finance`. Поручение в Room уже имеет исполнителя. Для таких строк отдельный
вопрос не создаётся. Почта Веранды и SePay исключены по идентификаторам источника
(`is_sepay_sender`, `sepay_sender_sql`), включая подбор и чтение чеков.

Финансист получает правила проекта и роли `finance` через `load_policy`. Для личных
проводок проект — `personal`. Для события без проекта нужен ответ владельца.
Разбор опирается на суммы из `event_money`, ответ владельца и доступную проводку,
если она уже есть. Сырой текст события и выдержки чеков в запрос не попадают.
Указанная, но недоступная проводка остаётся без отметки о завершении.

В `console_studio_items` (084) по ключу `finance_event_result / event_id` хранится одно
решение «Учесть», «Исключить» или «Уточнить» с причиной, проектом, источником и версиями
правил. Запись и постановка вопроса проходят в одной транзакции после повторной проверки
маршрута. `decisions` и `event_results` читают решения для обеих лент Входящих.
Поздний чек, сумма, подтверждённый ответ или смена правил запускают пересмотр.
Повтор той же квитанции не вызывает модель повторно.

## Порядок включения и откат

1. Дождаться штатной выкладки и занять блокировку развёртывания. Сверить
   `git rev-parse HEAD refs/vera3/deployed` с выпускаемым коммитом, проверить резервную
   копию БД, версии 084, 090–092, 094, 095, 098 и 101 в `schema_migrations`.
   Из корня репозитория с выключенными F5 и F8 выполнить последовательно

   ```sh
   bash vera3/scripts/apply_migration.sh vera3/infra/migrations/106_fin_explanations.sql &&
   bash vera3/scripts/apply_migration.sh vera3/infra/migrations/108_financier_runs.sql
   docker exec vera3-postgres psql -X -U vera -d vera -c "SELECT version FROM schema_migrations WHERE version IN ('106_fin_explanations','108_financier_runs')"
   docker exec vera3-postgres psql -X -U vera -d vera -c "SELECT to_regclass('fin_explanations'),to_regclass('fin_explain_rules'),to_regclass('financier_runs'),to_regclass('financier_suggestions'),to_regclass('financier_seen')"
   ```

2. При любой ошибке, отсутствии версии или таблицы остановиться. До переключения проверить
   сверку F1, контур счетов и доступность очереди `agent.office`. Запуск службы также
   включает синхронизацию и загрузку истории Bybit. Из `vera3/infra` подготовить
   `docker compose --profile finance build finance`. Сохранить предыдущие параметры
   защищённым способом, сохранить другие профили и адрес проекта в окружении.
3. Установить `FINANCE_SYNC=service`, пересоздать только пульт
   (`docker compose up -d --no-deps dashboard`), проверить значение внутри контейнера
   через `docker exec vera3-dashboard printenv FINANCE_SYNC`. Затем добавить `finance`
   к `COMPOSE_PROFILES` и выполнить `docker compose up -d --no-deps finance`.
   Подтвердить единственный цикл синхронизации и здоровье службы через
   `docker compose ps dashboard finance`. Проверить сверку сумм и отсутствие дублей.
4. Включить сначала `FINANCE_EXPLAIN=on`, затем `FINANCIER=on`. После каждого изменения
   выполнить `docker compose up -d --no-deps dashboard finance` и проверить результат.
   Последним включить `FINANCE_INBOX=on` в пульте, пересоздать только `dashboard`.
   Проверить журнал без содержимого событий, карточку агента и обе ленты. Убедиться,
   что новая передача даёт один результат, повтор не создаёт второго вопроса.

   ```sh
   docker exec vera3-postgres psql -X -U vera -d vera -c "SELECT kind,status,finished_at,summary->>'failed' FROM financier_runs ORDER BY id DESC LIMIT 5"
   docker exec vera3-postgres psql -X -U vera -d vera -c "SELECT body->>'decision',count(*) FROM console_studio_items WHERE kind='finance_event_result' GROUP BY 1"
   ```

5. При регрессии остановить службу командой `docker compose --profile finance stop finance`,
   вернуть исходные флаги и список профилей, пересоздать пульт и проверить возобновление
   прежнего режима синхронизации. Сохранить новые таблицы и журнал для разбора.

## Зависимости за адаптерами (только чтение)

Части приезжают в любом порядке. Каждая — за маленькой функцией; нет её таблицы или модуля на master —
адаптер возвращает `Unavailable(часть)` с причиной `not available yet`. Прогон тогда пишется со статусом
`partial` и списком `missing`.

| Часть | Что берём | Адаптеры |
|---|---|---|
| F1 (094) | проводки личного контура, остатки, курс | `deps_ledger.transactions`, `balances`, `fx_rate` |
| V2 (098) + D3 (#328) | чеки-кандидаты из `event_money` и уже связанные чеки (`deps.linked_receipts`) | `deps.money_near`: только видимые события (`not_hidden_sql`), без чека, уже связанного с другой операцией (`fin_tx_links.kind='receipt'`, D3 или владелец), и без пары, отклонённой владельцем (`receipt_rejected`) |
| F7 (101, #311) | обязательства и план платежей | `deps_plan.obligations`, `open_plan`, `rebuild_plan` (просрочку отмечает сам F7) |
| F5 шаг 1 (#312) | правила объяснений `explain_rules.explain` | `deps_plan.rule_explanation`: правило владельца первым, затем подтверждённый перевод |
| F5 шаг 2 (#322, 106) | правила владельца `fin_explain_rules`, готовые объяснения `fin_explanations` | `deps_plan.owner_rules`; без шага 2 — правил нет, объяснение по правилу не находится |
| H2 (104, feat/h2-*) | широкий промпт `agent_runtime.prompt` | `deps.prompt_runtime`; без H2 `agent.build_messages` держит тот же порядок блоков |
| D1 | финансовые входящие `reaction=to_finance` | `deps_io.finance_inbox` (по курсору и журналу `financier_seen`), `inbox_count`; Финансист не меняет `inbox_items` |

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

## Что уходит Брокеру

Событие разбора и ответы инструментов сериализуются в запрос модели, поэтому модель видит только
минимальные структурированные поля (`minimal.py`): у операции — `tx_fields` (сумма, валюта, дата, счёт,
метка контрагента банка, есть ли чек), у чека — `event_fields` (id события, сумма, валюта, дата, источник,
связан ли), у платежа плана — `plan_fields`, у обязательства — `obligation_fields`. Текста переписки,
выдержек чеков, описания операции и условий обязательства словами в запросе нет. Контекст Веры
(`/context/*`, поиск) модели не отдаётся.

Чеки — только уже связанные с текущей операцией разбора (`Ctx.tx_id`): связь D3 или владельца в
`fin_tx_links` (`deps.linked_receipts`, только видимые события). Кандидаты по сумме и времени
(`money_near`) модели не отдаются: совпадение не доказывает, что событие относится к этой операции, —
они идут владельцу предложением `event_link`. Запрос любого другого события — `{"error": "not_linked"}`
без данных (`NotLinked`). Тест `tests/unit/test_financier_broker_payload.py` перехватывает исходящий запрос к
Брокеру на синтетике с закладками в тексте и с несвязанным событием той же суммы и времени из другого
источника и проверяет, что ни закладки, ни это событие в запрос не попали.
Ограничение событий текущей операцией — не запрет по данным, а узкий контекст разбора: модели нужно
только то, что относится к этой операции.

## Инструменты модели

`tools.TOOLS` — `Tool` с именем, описанием и параметрами; `tools.catalog` отдаёт их модели,
`tools.call(name, args, Ctx)` выполняет (`tools.plain` — ответ в JSON; ошибка — только тип исключения).
Чтение: `tx.get`, `tx.search`, `balances.get`, `fx.rate`, `vera.receipts` (`tools.receipts` — чеки, уже
связанные с текущей операцией), `vera.event` (один такой чек), `obligation.find`, `plan.open`,
`forecast.compute` (`forecast.compute` — приход, расход и сальдо по валютам плюс итог в USD).
Предложения — всегда о текущей операции: `suggest.plan_paid`, `suggest.explanation`, `owner.ask`;
и `suggest.obligation`. Чек модель не предлагает: кандидатов она не видит, их предлагает сам разбор.
Контур проверяется в момент записи предложения (`OutOfScope`):
операция — из `refs`, платёж — из открытого плана. Объяснение не
предлагается, если операцию уже объясняет правило владельца или F5.

Цикл модели — `agent.run`: ответ JSON `{"tool", "args"}` или `{"done"}`, не больше `MAX_STEPS` шагов;
результат — `AgentResult`.

## Дневной разбор и ночной пересчёт

`review.review_tx` — одна операция: объяснение по F5 → кандидат платежа плана (`matching.plan_item_for`:
направление, валюта, сумма — точная или ±15% у оценки, окно ±7 дней; `matching.direction`) → кандидат
чека (ровно одно событие) → модель, если операция осталась неизвестной. `review.tx_print` — отпечаток операции.

- `passes.daily_pass` — новые операции после курсора (`runs.last_value`) и входящие `to_finance`.
  `inbox_cursor` продолжает расти, а восстановленное входящее с меньшим ID и связанной операцией
  остаётся доступным до отметки в `financier_seen`. Ошибки разбора повторяются в пределах существующего лимита.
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
  До миграции 108 возвращает HTTP 503 с объяснением, что хранилище ещё не обновлено.

Тесты: `tests/unit/test_financier_matching.py`, `test_financier_deps.py`, `test_financier_suggestions.py`,
`test_financier_tools.py`, `test_financier_passes.py`, `test_financier_card.py`,
`test_financier_broker_payload.py`; PostgreSQL —
`tests/integration/test_financier_runs_migration_pg.py`.
