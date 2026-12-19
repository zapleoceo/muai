# Обязательства и план платежей (F7, миграция 101)

Часть F7 «Офиса с нуля» (T1 §17.2). «Я должен» (`i_owe`) и «Мне должны»
(`owed_to_me`) переезжают из нынешнего календаря Финансов в свои таблицы.
Этот этап — схема, репозиторий, правила плана и перенос. Экраны «Я должен»,
«Мне должны» и ленту платежей делает отдельный PR. Чтение Финансов остаётся на
KV, служба `vera3-finance` не включается.

## Таблицы (101)

- `fin_parties` — контрагент: `name`, `entity_id` (сущность Веры), `kind`
  (`person`, `client`, `service`, `employee`, `other`).
- `fin_obligations` — обязательство: `direction`, `kind` (`debt`,
  `subscription`, `salary`, `project`, `bill`, `compensation`, `other`),
  `title`, `currency`, `total_amount`, `remaining_amount`, `terms`, `schedule`
  (правило плана), `status` (`active`, `paused`, `closed`), `source` (`agent`,
  `owner`, `bank_rule`, `migration`), `confidence`. Ещё три служебных поля:
  - `scope_ref` — личный контур (см. ниже);
  - `origin_ref` — откуда пришло (`ledger:<id записи>`,
    `calendar:<месяц>:<ключ>`), уникально: повтор переноса не дублирует;
  - `import_batch` — партия переноса, по ней откатывается одна партия.
- `fin_obligation_sources` — основание: событие Веры и выдержка.
- `fin_plan_items` — платёж плана. Срок — либо `due_on`, либо `due_text`
  («крайний срок 28.12.2026») с `due_latest` для сортировки; это проверяет
  ограничение таблицы. `slot` — место в правиле (`once` или `ГГГГ-ММ`),
  `(obligation_id, slot)` уникально. `status`: `planned`, `due`, `overdue`,
  `paid`, `partly_paid`, `cancelled`. `generated_by`: `rule` (пересчёт),
  `owner` (правка владельца), `agent`, `migration` (оплата, перенесённая из
  календаря). `tx_id` — операция из `fin_transactions`, без внешнего ключа,
  чтобы откат 101 не оставлял зависимостей.

## Личный контур

Только по списку. `scope_ref` равен `provider_ref` счёта из
`vera_shared.finance.scope.confirmed_refs` (F4, #301) или `manual:self`
(`MANUAL_SELF`). `allowed_scope(refs)` — допустимые значения. Чтение
(`list_obligations`, `plan_feed`) фильтрует `scope_ref IN allowed_scope(refs)`.
Запись (`upsert_obligation`) проверяет контур в момент записи и возвращает
`None` для чужого.

Запись календаря переносится, только если в ней явно `payer = self` и
`account_owner = self` (`record_scope`). Если счёт записи — счёт Mono или
Bybit из `fin_accounts` (`repo.account_refs()`), его `provider_ref` должен быть
в `confirmed_refs`. Так счета матери (`mono:<ключ>` под владельцем `mother`)
не попадают. Счёт без провайдера или пустой — `manual:self`.

## Правила плана — `vera_shared.finance.plan_rules`

Чистые функции, без базы и часов:

- `desired(schedule, left, today, skip=…)` — места плана по правилу:
  - `once` с `due_on` — разовый платёж в дату;
  - `once` с `due_latest` — плавающий срок, текст строит `floating_text`;
  - `monthly` — с `start` до `until` или до горизонта `HORIZON_MONTHS` (3)
    после текущего месяца. День 31 в коротком месяце — последний день
    (`due_day`, как в `ledger`).

  `left` — сколько долга ещё распределить: последний платёж равен остатку.
  `skip` — места, уже занятые оплатой или правкой.
- `merge(existing, want, today)` → `Merge` (`insert`, `update`, `cancel`):
  - Пересчёт правит и отменяет только свои строки (`generated_by = rule`) в
    открытых статусах. Отменённую свою строку он может вернуть.
  - Правку владельца, оплату и перенесённую оплату не трогает.
  - Повтор на результате даёт пустой `Merge`.
- `status_for(day, today)` — `overdue`, `due` или `planned`.
- `Slot`, `Existing`, `month_key`, `add_months` — служебные.

`plan_repo.rebuild_plan(obligation_id, today)` приводит план к правилу в одной
транзакции. Обязательство берётся `FOR UPDATE`. Условие «своя открытая строка»
повторено в самом `UPDATE`, поэтому правку владельца, пришедшую между чтением и
записью, ночной пересчёт не затрёт. У закрытого или приостановленного
обязательства открытые строки правила отменяются.

## Репозиторий — `vera_shared.finance.obligations`

- `upsert_obligation(draft, refs, batch)` → `(id, создано)` или `None` вне
  контура. Принимает `ObligationDraft`. Перенесённые оплаты (`PaidSlot`)
  пишутся строками `paid`, `migration`.
- `add_source(obligation_id, event_id, excerpt)` — основание, идемпотентно.
- `edit_plan_item(item_id, changes)` — правка владельца. Разрешены только поля
  `OWNER_FIELDS`. Строка становится `owner`.
- `mark_paid(item_id, tx_id, paid_amount)` — закрыть платёж операцией. Остаток
  обязательства пересчитывается из суммы оплат, поэтому повтор той же
  операцией ничего не меняет. Платёж, уже закрытый другой операцией, не
  перезаписывается: функция вернёт `False`.
- `list_obligations(refs, direction)` — действующие обязательства в контуре.
- `plan_feed(refs, start, end)` — лента. Сортировка — по дате или крайнему
  сроку, у плавающих `floating = true`.
- `undo_import(batch)` → `{"deleted": n, "kept": [id, …]}` — откат одной
  партии переноса (каскадом план и основания). Обязательства, которых после
  переноса коснулись — правка плана владельцем или агентом, привязанная
  операция (`tx_id`), основание, — не удаляются: их id возвращаются в `kept`
  и остаются с `import_batch`, чтобы их можно было найти.
- `migrated_totals()` — число и сумма перенесённых записей по (вид, валюта),
  только для сверки.

## Перенос из календаря

Источник — записи `bill`, `payable`, `receivable` из KV `finance` (как у
нынешнего календаря и `ledger`) и снимок `finance_calendar_snapshot`. KV
только читается, старые строки не удаляются. Сопоставление —
`vera_shared.finance.obligations_import`:

- `record_draft` — запись календаря:
  - `bill` → `i_owe/bill`;
  - `payable` → `i_owe/debt`;
  - `receivable` → `owed_to_me/debt`.

  Разовая запись даёт правило `once` и `total_amount`. Исполненная разовая
  запись (`settled`) переносится как `closed` с оплатой. Ежемесячный `bill`
  даёт правило `monthly`: оплаченные месяцы (`payments`) переносятся
  оплатами, остальные строит правило.
- `forecast_draft` — ожидаемый приход из снимка (`forecast`,
  `awaiting_evidence`) становится «Мне должны». Срок плавающий (`end` снимка),
  сумма ориентировочная (`min`). Запись `salary-date-only` без валюты и суммы
  не переносится.
- `build(rows, snapshot, accounts, refs)` → `ImportPlan`: черновики, записи
  для сверки и счётчик пропусков (`archived`, `scope`, `forecast`).
- `legacy_totals`, `draft_totals`, `parity` — сверка по (вид записи, валюта).
  Наружу идут только число строк с обеих сторон и `match`, без сумм.

Запуск — `dashboard.console.finance.obligations_import`:

```
python -m dashboard.console.finance.obligations_import            # dry-run
FINANCE_OBLIGATIONS_IMPORT=apply python -m dashboard.console.finance.obligations_import --apply
python -m dashboard.console.finance.obligations_import --undo <партия>
```

- **По умолчанию dry-run.** Запись идёт, только если выполнены оба условия:
  флаг `FINANCE_OBLIGATIONS_IMPORT=apply` (`mode()`; неверное значение —
  ошибка) и `--apply`. Иначе `run()` возвращает отчёт и ничего не пишет.
- Перед записью контур читается заново. Счёт, снятый с подтверждения после
  отбора, не попадёт (`out_of_scope_at_write`).
- Повтор ничего не дублирует. Уже перенесённое не перезаписывается: правка
  владельца после переноса сохраняется.
- Запись обязательства и построение его плана — разные транзакции. Поэтому
  каждый запуск пересчитывает план всех обязательств в контуре, и новых, и уже
  перенесённых. Если прошлый запуск оборвался между ними, повтор достроит план
  (`repaired` — сколько планов достроено). Пересчёт не трогает правки
  владельца и оплаты.
- Отчёт: `mode`, `candidates`, `skipped`, `written`, `parity`. После записи к
  нему добавляются `batch`, `repaired`, `out_of_scope_at_write` и
  `parity_tables` — сверка с таблицами.
- В журнале — только режим и числа. Сумм, названий и полей KV в журнале нет.
- Перенос ничем не вызывается по расписанию.

## Накат и откат

Накат: `scripts/apply_migration.sh infra/migrations/101_fin_obligations.sql`.
Миграция только добавляет пустые таблицы и идемпотентна. В очереди прода она
идёт после 099 (PLAN-waves-1-3).

Откат схемы — `infra/migrations/rollback/101_fin_obligations.down.sql`.
Скрипт лежит вне верхнего уровня `infra/migrations`, поэтому
`check_migrations.sh` его не видит. Как он работает:

- Пустые таблицы удаляются.
- Если в таблицах есть строки, все четыре целиком переезжают в схему
  `rollback_101`. В `public` остаётся ровно состояние до 101, данные можно
  вернуть: `ALTER TABLE rollback_101.<t> SET SCHEMA public`.
- Если в `rollback_101` уже лежит неразобранный прошлый откат, скрипт
  останавливается.
- Запись `101_fin_obligations` удаляется из `schema_migrations`.

Откат одной партии переноса без отката схемы — `--undo <партия>`.

Тесты:

- `tests/unit/test_finance_plan_rules.py`;
- `tests/unit/test_finance_obligations_import.py`;
- `tests/integration/test_finance_obligations_pg.py`. Он проверяет
  повторный накат, точный откат пустой и заполненной схемы, dry-run по
  умолчанию, контур при отборе и при записи, отсутствие дублей, журнал без
  сумм, правку владельца и повтор `mark_paid`. Ещё два случая: оборванный
  перенос и повтор, а также откат партии, который не удаляет тронутые
  обязательства.
