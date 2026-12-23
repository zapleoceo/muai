# Диспетчер Офиса v2 — раунды 0/5/10/15 с, тень, боевые оферы канарейки и SLA

Для проекта Vera резервный маршрут Telegram вызывает `next_task` с
`skip_office_intake=True`. Наличие записи `RoomTaskOriginRow` в этой же комнате
оставляет поручение в очереди Офиса. Голосовые команды и отдельный маршрут Veranda
сохраняют прежний порядок. Если бот уже ждёт квитанцию по поручению
Server_Dispatcher, он возвращает свою аренду без создания новой карточки.
Подтверждённая передача продолжается в исходном маршруте.

Статус: тень; боевые оферы (E4) — только для проектов `OFFICE_DISPATCH_CANARY`, флаг в проде пуст. Контракт — [office-ports.md](./office-ports.md),
аренда экземпляров — [office-lease-identity.md](./office-lease-identity.md),
маршрутизация — поток SOL A (`office/routing`, PR #134); с O1 тень и оферы идут на
`agents.pick` v2 (`pick_router()`) — [office-pick-discipline.md](./office-pick-discipline.md).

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

`shadow_pass(router)` (`office/dispatch/shadow.py`); цикл `run_forever` (`office/dispatch/live.py`)
раз в секунду зовёт его и боевой `live_pass`:

1. `shadow_repo.candidates` — задачи комнаты `main` за последние 30 мин в статусе
   `open`/`in_progress` без живой аренды исполнителя: свободные или у старого
   диспетчера (`vera`, тогда `legacy_holder='vera'`). `blocked`, `done`, `cancelled` и
   задачи у исполнителя не берутся.
   Перед ограничением в 50 задач только теневой проход отбирает карточки, у которых
   в текущей эпохе отсутствует хотя бы один наступивший раунд. При одинаковом
   времени создания порядок задаёт идентификатор задачи. Поэтому уже проверенная
   пачка пропускает следующие карточки вперёд до наступления своего нового раунда.
   Боевой проход не читает журнал тени.
2. `shadow_repo.offer_epoch` — эпоха оферов только для чтения: тень строк
   `office_task_dispatch` не создаёт (их пишет боевой диспетчер с E4); нет строки —
   стартовая эпоха 1. Поэтому при переходе на E4 в `office_task_dispatch` нет теневых
   строк, которые можно принять за живые оферы (room #8721).
3. Для каждого наступившего раунда — `Router.decide(RouteContext, now)` через `decide_bounded` с пределом
   `ROUTER_TIMEOUT_S` (0,5 с) на попытку. Первый ответ после простоя бывает дольше, поэтому попыток
   `ROUTER_TRIES` (две); сбой — `reason=router_error`, превышение —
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

## Адаптер SolRouter (поверх #134)

`SolRouter` (`office/dispatch/route_adapter.py`) реализует порт `Router` через `route()`
SOL A. Собирается сервером с явными зависимостями: доверенная `room`, множество известных
`projects`, `ExecutorPolicy`, `RulesSource`, `ExecutorDirectory`
(порты политики — `office/ports/routing_policy.py`; заглушки `DenyAllPolicy`, `NoRules`).
Условия Dot (room #8734, #8755):

| Случай | Ответ |
|---|---|
| комната задачи ≠ комнаты адаптера (main не берётся неявно) | `untrusted_room` |
| `project=None` или проект не из известных | `unknown_project`, политику не спрашивает |
| политика вернула пусто — «никому», а не «всем» | `none_authorized` |
| нет активного правила для типа (`default` — только явным правилом) | `no_rule` |
| неоднозначные правила или снимки (`route()` бросает `ValueError`) | `routing_invalid` |
| иначе | ответ `route()`: `ranked` / `none_eligible` / `pin_unavailable` |

Время: БД отдаёт UTC без tzinfo; `as_utc` один раз делает aware UTC из `now` до запроса
каталога, и это же значение уходит в `ExecutorDirectory.snapshots` и в `route()` (room
#8767); `ready_until` и `paused_until` снимков тоже переводятся в aware UTC, проверка
aware-времени в `route()` не ослаблена.
Граница TTL: `ready_until == now` — не готов.

## Политика допусков и правила (миграция 074)

С 074 бот при `OFFICE_DISPATCH=shadow` запускает тень с `SolRouter`, собранным
`shadow_router()` (`office/dispatch/wiring.py`), а не с `NoRouter`:
`projects=None` (список проектов не фиксируется — допуск решает политика; задача без
проекта — `unknown_project`), политика `GrantPolicy` над `PgExecutorIndex`, правила
`PgRulesSource`, каталог `PgExecutorDirectory` — реестр SOL B
([office-registry-adapter.md](./office-registry-adapter.md), миграция 075).

- **Допуск проекта** — `office_project_grants` (`OfficeProjectGrantRow`): кому из
  принципалов (имя токена, как `client_of`) разрешены задачи проекта в комнате. Только
  дописывание: `set_project_grants(room, project, principals, changed_by, reason)`
  (`office/routing/grants_service.py`) пишет новую версию (`append_grant`: max + 1;
  гонка двух записей упирается в PK и даёт `GrantVersionConflict`), текущая —
  наибольшая (`current_grant`). Все версии — журнал (`grant_history`,
  `project_grant_history` → `GrantVersion`). Нет версии, пустой список или битая
  запись (`principals_of`) — «никому». Проект — канонический ключ `project_key` (trim +
  casefold, затем только непустой ASCII `KEY_RE` = `^[a-z0-9][a-z0-9_.-]{0,63}$`; ASCII
  проверяется у исходного имени до casefold, иначе `K` (знак кельвина) или `ſ` дали бы ASCII-ключ;
  `office/routing/project_key.py`, room #8799): `Vera`, `vera` и ` VERA ` — один допуск;
  пишется и ищется только по ключу, недопустимое имя — `BadProjectKey`, а CHECK
  `ck_office_project_grants_key` (регулярное выражение) держит тот же алфавит в БД.
  `SolRouter` приводит проект задачи к ключу (`project_key_or_none`) до всех проверок:
  явный список `projects`, политика и проекты снимка сравниваются по нему; недопустимое
  имя — `unknown_project`.
- **Принципал → исполнители.** Допуск выдаётся принципалу, а не экземпляру: экземпляр
  эфемерен. `GrantPolicy` переводит принципалов в `executor_id` через порт
  `ExecutorIndex.executors_of` (реестр SOL B, `PgExecutorIndex`); заглушка `NoExecutors`
  отвечает «никому» — тогда `none_authorized` даже при выданном допуске.
- **Версия политики в журнале.** `ExecutorPolicy.authorized` отдаёт `Authorization`
  (исполнители + версия допуска); `SolRouter` кладёт её в `RouteOutcome.policy_version`,
  тень пишет в `office_dispatch_shadow.policy_version` (074, nullable). Запись решения
  идентифицирует раунд `(room, task_id, offer_epoch, round)` — по нему же идемпотентность;
  `policy_version` при ней — атрибут: при какой версии допуска принято решение (room
  #8791), а не часть ключа уникальности. Смена допуска внутри эпохи записанные раунды не
  пересчитывает; ключ принятия и пересчёта — E3/E4 (офер и CAS), не тень (#8796).
- **Правила** — `office_routing_rules` (`OfficeRoutingRuleRow`, блок контракта e0-1
  дословно). `PgRulesSource` отдаёт активные правила типа задачи через `active_rules`;
  `rule_of` требует в `candidates` непустой список tier, иначе `ValueError` и тень пишет
  `router_error` (ошибка конфигурации видна, а не превращается в «никому»).
- **Запись** — пульт (SOL C); до него владелец из консоли сервера:
  `python -m vera_shared.office.routing.grants_cli set --project Vera --principals
  claude,codex --by dima --reason "…"` и `… show --project Vera`.

Что увидит тень: без допуска — `unknown_project` / `none_authorized`; с допуском, но без
зарегистрированных исполнителей принципала — `none_authorized`; без правила — `no_rule`;
с правилом, но без готовых исполнителей с подтверждённым доступом к проекту —
`none_eligible` (пока нет доверенной проверки доступа, это всегда так); с ними — `ranked`
и список «кому бы отдали».

### Условия перед боевой интеграцией (E3/E4, не в этом адаптере)

- Совет триажа: ключ записи минимум `(room, task_id, offer_epoch)` — уникальный индекс
  `office_triage_results` в контракте e0-2 (room #8755).
- Перед записью офера и `office_accept` сверять актуальную версию правила/политики и
  допуски исполнителя в той же транзакции; фейковый CAS в тестах не доказывает
  атомарность в проде (#8755).
- Реестр (SOL B) подтверждает доступ к конкретному проекту, рабочему дереву и
  инструменту безопасной пробой; возврат nonce или `office_hello` доказательством не
  считается. Утеря ответа на пробу — управляемое продление/повтор пробы (#8756).

## Боевые оферы и CAS office_accept (E4, миграция 076)

Дизайн согласован с Dot до кода (room #8897, #8899, #8903). Схема исполнителей утверждена
владельцем 13.12: канарейка — клиент на машине с живой сессией Claude; основной путь —
исполнители брокера на сервере. Контракт — [office-ports.md](./office-ports.md#executor--исполнитель-экземпляр).

Проекты из `OFFICE_SELF_PICKUP` оферов не получают: [office-self-pickup.md](./office-self-pickup.md).

**Флаг.** `OFFICE_DISPATCH_CANARY` — канонические ключи проектов через запятую
(`canary_projects`, `is_canary`, `office/dispatch/canary.py`). Флаг читается из окружения
процесса на каждом проходе, в каждом `office_wait` и в каждом `office_accept`. Пусто — ни
одного офера. Новое значение действует, как только процесс его перечитал: в контейнере это
пересоздание `mcp` и `bot-telegram` с новым `.env`, не мгновенно во всех процессах (#8917).
С этого момента новые accept получают `offer_lost`, не дожидаясь срока открытых оферов.
Уже выданные аренды завершаются штатно. `OFFICE_DISPATCH` остаётся `shadow`; тень пишется
и для канареечных задач.

**Проход.** `live_pass(router)` → `offer_due(router, room, task_id)` (`office/dispatch/live.py`):
- под блокировкой строки задачи (`_locked`, та же, что у ручного claim) истёкшие оферы
  становятся `expired`;
- открытый офер раунда — второго нет; задачу, взятую иначе, офером не догоняют;
- офер пишется только для раунда текущего окна (`current_round`: от срока раунда до срока
  следующего, последний — плюс 5 с; вне окон — ничего). Пропущенный раунд, где не было
  кандидата, не догоняется и не рождает просроченный офер (#8918);
- `Router.decide` выполняется вне блокировки. Затем под ней перепроверяются задача,
  канарейка, эпоха и то, что окно того же раунда ещё открыто, и пишется офер
  (`OfficeOfferRow`). Успешный ответ O1 имеет код `picked`, ответ SolRouter — `ranked`. Офер получает первый исполнитель, которому в этой эпохе ещё
  не предлагали; срок — конец окна. Вместе с офером пишется событие `offer_sent`;
- строку `office_task_dispatch` (эпоха 1) заводит боевой диспетчер
  (`offers_repo.dispatch_row`, `offers_repo.dispatch_epoch`).

**Восстановление доставки Входящих.** Фоновая доставка возобновляет ожидание
после смены ответственного на известный адрес Room. Если срок подтверждения
истёк, `reopen_offer` использует текущий допуск и готовность зарегистрированного
исполнителя. Офер с новой эпохой появляется только для свободной карточки
проекта канарейки. Повторная доставка выбирает экземпляр, которому эту карточку
ещё не предлагали. Квитанцию доставки создаёт `office_accept` после проверки
привязки рабочей папки и получения аренды. Состояния `escalated` и `unroutable` продолжают наблюдение до
подтверждённого поступления.
Значения `OFFICE_DISPATCH_CANARY` и `OFFICE_EXECUTOR_TIERS` передаются из
Compose в процессы Пульта, MCP, бота и диспетчера (`dispatcher` выполняет ту же доставку), чтобы офер, выдача и приём читали
одинаковый набор проектов и исполнителей.

**Возврат в open — новая эпоха** (находка интеграционного дерева #175). Если в текущей
эпохе уже есть принятый офер, а задача снова `open` без живой аренды (исполнитель отпустил
её release-ом в `open`), проход под блокировкой строки задачи сдвигает эпоху
(`offers_repo.advance_epoch`): `offer_epoch + 1`, `updated_at` = момент возврата. С этой
эпохой раунды 0/5/10/15 с отсчитываются от `updated_at`, а не от `created_at`; старый офер
даёт `offer_lost` (эпоха не совпала), его `Accepted` больше не повторяется (аренда уже
другая). Сдвиг — только при реальном переходе в `open`: `done`, `blocked` и просроченная
аренда в `in_progress` эпоху не трогают (последнее — работа сторожа). Параллельные проходы
сериализуются на строке задачи, поэтому эпоха растёт ровно на один. Такие задачи проход
находит и вне окна `WINDOW` по `created_at` — `offers_repo.reopened`: свободные `open`
с принятым офером текущей эпохи или с эпохой, начатой внутри окна. Задача, взятая ручным
claim и отпущенная в `open`, принятого офера не имеет и новой эпохи здесь не получает. Если исполнителю
брокера её ни разу не предлагали, это сделает `retry_pass` (ниже).
Экземпляр, который уже принимал задачу и вернул её в `open`, в новой эпохе её не получает
(`offers_repo.earlier_acceptors`), даже если он единственный кандидат: иначе тот же отказ
(канарейка A без сессии на проект, брокер без workspace) повторялся бы каждый проход.
Тогда задача ждёт другого исполнителя, ручного claim или сторожа. Возврат человеком (событие
`unblocked` или `start_approved` с `source_kind=human`, либо закрытие прогона владельцем) снимает этот запрет. Карточку с неразобранным
прогоном брокера (`broker_marks.unresolved`) получают только исполнители `broker-*`, включая прежний.

**Повтор для исполнителей брокера** (`office/dispatch/retry.py`, SQL — `retry_repo.py`). Касается
только принципалов `broker-*`, обычные исполнители v2 получают оферы как прежде.

- *Занятый проект.* Кандидат, в чьей заявке (`projects_available`) нет проекта карточки,
  пропускается (`split_busy`, `free_projects`), и офер получает следующий. Заявка только убирает
  кандидата и доступа не даёт. Пропуск один раз за эпоху пишется событием `offer_declined` с
  причиной `project_busy` (`record_busy`).
- *Ни одного предложения.* Пока шли раунды карточки, все исполнители брокера были заняты (`none_free`),
  Router не ответил или диспетчер перезапускался. Такую карточку `candidates` берёт только при
  `OFFICE_OFFER_MISSED=on` (`offers_missed`, сервис `bot-telegram`, по умолчанию `off`): иначе после включения исполнителю сразу
  ушли бы все старые карточки проекта. Перед включением просмотри их список. Паузы для
  неё нет: офер уходит первым проходом после освобождения исполнителя, то есть примерно за 15 секунд.
  До первого предложения (`RetryHistory.offered`) `WAIT_LIMIT` не идёт, и подбор она не прекращает.
  Карточка на паузе владельца офера не получает. Проектов `OFFICE_SELF_PICKUP` это не касается: в канарейку они не входят.
- *Временные причины:* пропуск, отказ `busy` или `quota`, истёкший офер (брокер отвечал слишком
  долго), отказ `disabled` (профиль брокера выключен), возврат с пометкой `returned_<причина>`
  (`mark_returned`; причины — `TEMPORARY`: `busy`, `quota`, `disabled`, `host_fault`, `run_lost`).
  Две последние — сбой сервера брокера ([office-broker-executors.md](./office-broker-executors.md),
  «Сбой сервера»), их считает `returned_times`: на третьем карточка `blocked`. Прочие отказы
  и возвраты постоянны: этому экземпляру карточка не вернётся, пока её не вернёт человек. В выборку
  `candidates` входят и свободные карточки с неразобранным прогоном, если их хоть раз предлагали
  исполнителю `broker-*`. Нет ни одного такого исполнителя в реестре (`has_broker_executors`) — очередь
  не читается.
- *Проход* `retry_pass` идёт раз в `RETRY_EVERY_S` (15 с) по свободным карточкам канарейки с
  временной причиной или без предложения: не больше `RETRY_BATCH` (20) карточек и `RETRY_BUDGET_S` (2 с), чтобы не задержать
  живые оферы. Следующий проход берёт ещё не просмотренные, поэтому доходит до всех. `retry_due` после окна раундов и паузы открывает новую эпоху с офером одному
  свободному исполнителю брокера. Паузы `RETRY_DELAYS`: 1, 2, 5, 10, 20, 30 минут, затем шесть раз
  по часу. Начало эпохи даёт `epoch_start`. Исполнитель с открытым офером другой карточки
  пропускается (`with_open_offer`). Номер повтора хранится в поле `retry` события `offer_sent` (`RetryHistory`, `RetryPlan`).
- *Ожидание.* Пока слот или проект занят (`has_free_broker`: исполнитель `ready`, срок `ready_until` не
  истёк, паузы нет) или карточка на паузе, ждёт зависимость или
  отдана адресно, повтор не тратится. Пауза исполнителя до названного сброса лимита подписки в
  `WAIT_LIMIT` не входит: `note_end` пишет её в `office_executor_events` (`QUOTA_PAUSE`,
  `record_quota_pause`), `quota_pauses` читает (тип `Pauses`), `RetryPlan.waited` вычитает. SQL —
  `waits_repo.py`. Пауза без названного срока считается обычным ожиданием.
- *Счёт.* Повтор, на который ответили `busy` или `returned_busy`, растит паузу (`tries`), но не тратит
  попытку (`attempts`). Возврат человеком, закрытие прогона владельцем (`checked`) и начатый прогон (`started`) начинают счёт и ожидание заново,
  ручной захват — только ожидание.
- *Предел:* 12 попыток или `WAIT_LIMIT` (24 часа) без свободного исполнителя либо после 12 повторов на
  занятый слот. В начало заметки
  один раз пишется причина, в журнал — `watchdog_action` с действием `offers_exhausted`. Карточка
  остаётся `open`, её можно взять вручную, повторов больше нет. Для `dot` уходит одна
  сводка в день на все такие карточки (`summarise_give_ups`, выборка `given_up`). Заметка владельца не обрезается.
- *Без второго прогона.* Повтор — обычный офер, аренду даёт только `office_accept`. Карточка, у
  которой прогон мог остаться, стоит в `blocked`, а возвращённая оттуда доводит прежний прогон.
- Офер пишет `issue_offer` (`office/dispatch/issue.py`, там же `offer_deadline`, `offer_data`,
  `awaits_executor`, `LAST_OFFER_TTL`).

Выборка `offer_candidates` учитывает текущие раунды 0/5/10/15 с и отбирает проекты
канарейки до ограничения размера пакета. Перед выдачей, повторным предложением и приёмом
`can_receive_offer` проверяет возможность автоматического подхвата по правилам Room.
При приёме заново проверяются доступ, текущие лимиты и аренда.

SQL — `office/dispatch/offers_repo.py`: `dispatch_row`, `dispatch_epoch`, `advance_epoch`,
`reopened`, `earlier_acceptors`, `task_offers`, `offer_address`, `offer_for_update`, `withdraw_open`.

**Выдача.** `office_wait` отдаёт оферы (`deliverable_offers`, `office/dispatch/delivery.py`)
только исполнителю в статусе `ready` и только по проектам, стоящим в канарейке. Офер
всегда непрозрачен: `offer_id`, `offer_epoch`, `expires_at` (#8918, #8939). Задача, проект и
заголовок приходят только в ответе подтверждённого `office_accept` (`Accepted.project`,
`Accepted.title`).

**CAS `office_accept`** (`office/dispatch/accept.py`). Одна транзакция и одна сериализация
с ручным claim. Блокировки берутся по порядку: строка задачи FOR UPDATE, затем офер, затем
исполнитель. Сам офер читается только после блокировки задачи: до неё — лишь его адрес
(`offer_address`), без загрузки объекта. Под блокировками проверяется:
- офер свой, `sent`, той же эпохи и не истёк;
- проект в канарейке;
- эпоха `office_task_dispatch` не сменилась;
- у задачи нет живой аренды.

Затем та же чистая `route()` по снимку этого исполнителя, собранному из заблокированных
строк, проверяет текущий допуск принципала, правило, готовность текущей эпохи экземпляра,
квоту, ёмкость (`max_parallel` против живых аренд) и подтверждённый доступ к проекту
(порт `ProjectAccess`; в проде `NoVerifiedAccess`, поэтому `not_allowed`). После неё
`check_new_lease` (как у `room_task_next`).

Проверка допуска, правила и доступа сериализована с их отзывом (#8917). Допуски и правила
версионируются дописыванием, и новая строка не конфликтует со строками, которые читает
accept. Поэтому accept держит разделяемую advisory-блокировку политики
(`hold_policy`, `office/routing/policy_lock.py`) от перепроверки до commit. Запись допуска
(`append_grant`), правила (`append_rule` через `set_routing_rule`, `grants_cli rule`) и
отзыв доступа к проекту берут её исключительной. Отзыв ждёт commit идущего accept, а
accept после отзыва видит новую версию. Порт `ProjectAccess.verified` получает
`session=` транзакции accept. Правила меняются только так, не прямым SQL.

Только после этого:
- аренда на `(instance, epoch)` через `apply_claim`;
- офер `accepted` с её fencing;
- события `claimed` (`via=office_accept`) и `offer_accepted`;
- прочие открытые оферы задачи отзываются.

Повтор после потери ACK возвращает ровно прежний `Accepted`, если совпадают все условия:
тот же экземпляр той же эпохи, та же эпоха офера, аренда жива и её текущий fencing — тот,
что выдал этот accept. Аренда не продлевается, новая не выдаётся. Иначе `offer_lost`:
другая эпоха офера, истёкшая аренда, аренда, перенесённая другим экземпляром, или resume.

`office_decline` — офер `declined` с причиной и событием `offer_declined`. Следующий раунд
уходит следующему исполнителю.

**Отказы наружу** — только кодами (`vera_mcp/tool_errors.REFUSALS`): `offer_lost` и
`not_allowed`, без внутреннего текста.

**Откат.** Очистить `OFFICE_DISPATCH_CANARY`. Таблица остаётся, данные не трогаются.

**Чего здесь нет.** Канарейка A (клиент берёт офер только при свежем подтверждении живой
сессии и её рабочего каталога; после accept — ACK подхвата или fenced release, #8903)
делается отдельным PR в клиенте. Исполнители брокера (D) — отдельный профиль с
минимальными правами и своими доказательствами. Черновик — [office-broker-executors.md](./office-broker-executors.md). Реальных оферов нет, пока нет проверяющего
доступа к проекту и пока флаг пуст.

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

## Таблицы (миграции 068, 074, 076)

- `office_task_dispatch` (`OfficeTaskDispatchRow`) — блок контракта e0-1 дословно.
- `office_dispatch_shadow` (`OfficeDispatchShadowRow`) — только тень; без FK на
  `office_executors` (реестр — SOL B).

- `office_project_grants`, `office_routing_rules` (074) — см. «Политика допусков».
- `office_offers` (`OfficeOfferRow`, 076) — блок контракта e0-1 дословно; события
  `offer_sent`/`offer_declined`/`offer_expired`/`offer_withdrawn`/`offer_accepted` в CHECK
  `room_task_events`.

Выкатка: бэкап → `apply_migration.sh 068_office_dispatch_shadow.sql` → мёрж → деплой с
`OFFICE_DISPATCH=old` → проверка → `OFFICE_DISPATCH=shadow` в `.env` и перезапуск
`bot-telegram`. Откат: `OFFICE_DISPATCH=old`; таблицы остаются.

## Тесты

`tests/integration/test_office_accept_pg.py` (E4, Postgres):
- гонки: три accept одного офера, accept против ручного claim, ёмкость;
- повтор без продления и resume;
- снятие канарейки и перепроверка допуска;
- истечение и следующий раунд;
- 076 идемпотентна.

`tests/unit/test_office_accept.py` — те же сценарии последовательно на SQLite и коды
отказов через `MCPServer`. Общая синтетика — `tests/office_e4_synthetic.py`.

`tests/integration/test_office_dispatch_shadow_pg.py` — конкурентные проходы,
«рестарт», окно и фильтры, SLA на Postgres, тень с `SolRouter` (пишет только
`office_dispatch_shadow`: ни эпох, ни аренд, ни сообщений). `tests/unit/test_office_route_adapter.py` —
валидный маршрут, неизвестный проект/ACL, граница TTL, комната, UTC. `tests/unit/test_office_v2_dispatch.py` —
расписание, режим, статистика, `NoRouter`. `tests/unit/test_office_routing_grants.py` —
версии допусков, отказ по умолчанию, правила, `shadow_router` от `unknown_project` до
`ranked`, `grants_cli`. `tests/integration/test_office_routing_policy_pg.py` — 074
идемпотентна и совместима с контрактом, гонка записей допуска, тень с `GrantPolicy`
без эпох и аренд.
