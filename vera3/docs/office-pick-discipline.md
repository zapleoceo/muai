# O1 «Офис с нуля»: выбор исполнителя (`agents.pick` v2) и дисциплина (миграция 099)

Карточка `office-redesign-o1-agents-pick`. Основа — T1 §6.3, §7 и решение владельца v4
(«ленивый агент» 15 мин, три шага подряд без чьего-либо разрешения). Принцип T1 §0 п. 2:
между агентами нет преград — O1 не добавляет ни одного подтверждения; где T1 допускал
выбор, взят вариант с меньшим числом преград.

Статус: **тень** на неделю. Выбор пишет `office_dispatch_shadow` (рядом со старым
диспетчером, поле `legacy_holder`), дисциплина — `office_discipline_log` с `mode='shadow'`.
Переключение — после разбора недели тени: `OFFICE_DISCIPLINE=on` и отдельным выкатом
боевые оферы (`OFFICE_DISPATCH_CANARY`, затем режим `new`).

## Выбор исполнителя

Чистая функция `pick(project, candidates, rule, now=…, exclude=…)` в
`office/pick/rank.py` возвращает `Pick(reason, ranked, rule_version)`; `Pick.executor_id`
— первый из `ranked` или `None`.

Фильтр (только то, что требует T1):

| Условие | Как проверяется |
|---|---|
| доказанный доступ к проекту | проект в `PickCandidate.projects` — только из `office_access_results` через `PgProjectAccess` (привязка включает версию допуска, поэтому отдельной проверки допуска нет). Заявка клиента из `office_hello` не в счёт |
| жив | статус `ready` или `busy`, `ready_until` в будущем, нет паузы |
| лимит не исчерпан | `limits_exhausted`: `quota_state='exhausted'` или окно самоотчёта A1 с `percent_used ≥ 100`, которое ещё не сбросилось |
| свободный слот | `active_leases < max_parallel` |

Причины без выбора: `no_project`, `no_access` (ни у кого нет доказанного доступа),
`none_free`. Исполнитель с неизвестным доступом **просто не получает предложение** — рукопожатия
и отказа нет (T1 §16, правка O1).

Ранжирование: уровень качества из `office_routing_rules.candidates` (`current_rule` — последняя
активная версия для типа задачи) → цена (`price_class`: 0 — сессия на подписке, 1 — воркер
брокера `aibroker-*`, который платит за вызов) → загрузка (`active_leases / max_parallel`) →
`executor_id`. Уровень, которого нет в правиле, и отсутствие правила **не исключают**
исполнителя: он идёт после названных уровней.

Данные: `PgPickDirectory(room).candidates(now)` (`office/pick/directory.py`) — исполнители
текущей эпохи из реестра, живые аренды, доказанный доступ. Порт `PickDirectory` позволяет
подставить свой каталог в тестах.

`PickRouter` (`office/pick/router.py`) реализует порт Router диспетчера: `decide(ctx, now)`
отвечает `RouteOutcome(reason, rule_version, ranked)`; `choose(project, now, exclude=…)`
отдаёт сам `Pick`. Контракт D1 → O1 из T1 §11 — `pick_executor(router, project, now)`:
`executor_id` или `None`. Сборка для прода — `pick_router()` в `office/dispatch/wiring.py`;
теневой и боевой цикл бота (`OFFICE_DISPATCH=shadow`) идут на нём. Прежний
`shadow_router()` (SolRouter) остаётся для сравнения в тестах и снимается в X1.

## Дисциплина

Правила — `room/discipline_rules.py`, чистые, время аргументом. `rule_for(state)` по attention
карточки выбирает лестницу, `due_steps(rule, anchor=…, next_checkpoint_at=…, done=…, now=…)`
отдаёт наступивший несделанный шаг (не больше одного за проход: после простоя лестница
не срабатывает целиком разом), `Step` — шаг с якорем и сроком.

| Лестница | Когда | Шаги |
|---|---|---|
| `checkpoint` (в работе) | отметка не реже 30 мин: `checkpoint_due` берёт контрольную точку исполнителя, но не позже 30 мин после якоря | `remind` держателю → через 15 мин `release`: аренда снята, карточка `open`, предложение следующему |
| `lazy` (`blocked` с держателем или `open` с автоподбором) | 15 мин без единого события попытки | `nudge` → через 15 мин `escalate` всем → через 15 мин `handoff`: аренда снята (если была), предложение следующему |

Якорь — время последнего события карточки, кроме событий сторожа (`watchdog_action`,
`lease_expired`); у открытой карточки — не раньше момента, когда её отпустили. Любая попытка
(прогресс, вопрос, смена состояния, приём, офер) даёт новый якорь, и лестница начинается
заново. Не трогаются: вопрос владельцу, пауза, ожидание с датой, после recover, передача в
пути, карточки с квитанцией и открытые карточки без автоподбора (у них своя причина ожидания).
Срок `next_checkpoint_seconds` в `room_task_progress` не ограничивается — 30 мин считает
дисциплина, ничьи вызовы не отвергаются.

«Следующий» — `pick_executor` с исключением текущего экземпляра держателя. Fencing не
меняется: старый держатель после снятия аренды писать не может (как и раньше у сторожа).

Проход — `discipline_pass(router, now)` (`office/pick/discipline.py`); вызывается из цикла
сторожа дашборда (`discipline_step` в `dashboard/watchdog_loop.py`) раз в минуту. Каждая
карточка в своей транзакции; сбой одной не останавливает остальные.

Режим — `discipline_mode()` (`room/discipline_mode.py`), env `OFFICE_DISCIPLINE`:

| Значение | Что происходит |
|---|---|
| `off` | ничего |
| `shadow` (по умолчанию) | только строка в `office_discipline_log`; действует прежний сторож |
| `on` | строка в журнале, событие `watchdog_action` (`action=discipline`) и сообщение в Комнату; напоминания сторожа о контрольной точке выключаются (`decide(..., checkpoints=False)`), чтобы не было двух напоминаний |

## Миграция 099

`infra/migrations/099_office_discipline.sql` — новая таблица `office_discipline_log`
(модель `OfficeDisciplineLogRow`): `room, task_id, rule, step, anchor, mode, decided_at,
holder, target, data`; уникальность `(room, task_id, rule, step, anchor)` — шаг один на якорь,
два прохода не дублируют. Признак «ленивый» для карточки и для «Агентов» (A3) — последняя
строка `rule='lazy'` текущего якоря. SQL — `room/discipline_repo.py`: `candidate_ids`,
`last_attempt_at`, `done_steps`, `record_step`.

Откат — `OFFICE_DISCIPLINE=off` или прежний код; таблица остаётся.

## До включения боевого режима

Тень доказана тестами: проход дисциплины в `shadow` не меняет `room_tasks`, аренды,
передачи, журнал карточек и сообщения Комнаты (`test_shadow_full_ladders_change_no_task_lease_handoff_or_message`),
теневой проход выбора пишет только `office_dispatch_shadow` (`test_shadow_with_pick_router_writes_only_the_shadow_table`),
а `pick` никогда не предлагает исполнителя без доказанного доступа (`test_pick_never_offers_outside_proven_access`).

Для `OFFICE_DISCIPLINE=on` и боевых оферов на `pick` (замечание DOT, room #13214) отдельным
шагом нужны: тесты переходов при недавнем прогрессе и при действующей аренде (снятие только
по правилу, без гонки с прогрессом держателя) и своя сверка `office_accept` с `pick` (сейчас
accept проверяет через `route()`).

## Неделя тени: что смотреть

- `office_dispatch_shadow` за неделю: доля `picked` против `no_access` / `none_free`;
  совпадение первого из `executor_ids` с `legacy_holder`. Много `no_access` значит, что
  проверяющий доступа ещё не дал результатов — это данные, а не ошибка выбора.
- `office_discipline_log`: сколько шагов в день по лестницам; карточки, которые были бы
  переданы (`release`, `handoff`), и кому (`target`).
