# Реестр исполнителей Офиса v2 — адаптер SOL B для тени (E1, миграция 075)

Чистые правила готовности SOL B (`office/registry/readiness.py`,
[office-registry-sol-b.md](./office-registry-sol-b.md)) получают здесь хранение в
Postgres, MCP-инструменты и выход в маршрутизацию: порты `ExecutorDirectory` и
`ExecutorIndex` для `SolRouter` теневого диспетчера ([office-dispatch.md](./office-dispatch.md)).
Только тень: инструменты задач не выдают, оферов и аренд нет, боевого accept нет.
Решения по дизайну — Dot, room #8791.

## Поток исполнителя

1. Каждый исполнитель вызывает `room_executor_register(model, label, session)` и сохраняет
   личный handle (`executor_id = instance_id`). До получения заданий прочтите и сохраните
   локально правила, сверьте SHA-256 и вызовите `room_rules_ack`. См. [правила](agent-room.md)
   и [описание экземпляра](./office-lease-identity.md).
2. `office_hello(instance, runtime, machine, account, projects_available, max_parallel, registration_version)` —
   строка `office_executors`, статус `enrolling`. Принципал — из токена, tier — из
   серверного конфига. `projects_available` и прочее — заявка клиента (`HelloClaim`), в
   снимок она не попадает. Повтор hello той же эпохи обновляет заявку и не трогает статус.
   Hello после resume (эпоха экземпляра выросла) — `reconnect` SOL B: готовность
   сброшена, событие `reconnect`. Необязательные `name` и `session` — имя, заданное
   владельцем, и метка сессии из `room_post`. Имя и метка записываются в проверенный
   экземпляр в одной транзакции с регистрацией. Пульт показывает имя в «Агенты → Команда».
3. `office_wait(instance)` — без удержания соединения (в E1 оферов нет). Продлевает
   живую готовность (`refresh_on_wait`, окно `READY_TTL_S` = 180 с; истёкшая —
   `offline` и событие `ready_expired`). Исполнителю в `enrolling`/`offline` выдаёт пробу
   `{probe_id, challenge, expires_at}` (`PROBE_TTL` 60 с).
4. `office_probe_result(instance, probe_id, answer)` — ответ на пробу (challenge как есть).
   Засчитанная проба текущей эпохи — единственный путь в `ready`.
5. `office_state(instance, status, quota_state, quota_reset_at)` — самоотчёт
   `busy`/`sleeping`/`quota`/`offline`; `ready` выставить нельзя (`NotAllowed`).
6. `office_report(instance, limits, limits_source, work, model, plan, provider_account, hardware)`
   — самоотчёт паспорта v3 при каждом заходе и не реже раза в 30 минут (см. ниже).

Инструменты — `vera_mcp/office_executor_tools.py`, только в room-MCP. Включаются
поимённо: `OFFICE_EXECUTOR_TOOLS=claude` — список принципалов (`allowed_principals()`),
остальным вызов отказывает (`PermissionError`); пусто — инструменты не регистрируются
(`enabled()`). Канарейка: первым claude (сессии на Acer), затем codex.

С E4 к ним добавлены `office_accept` и `office_decline`, а `office_wait` несёт оферы
проектов канарейки живому `ready` — см. [office-dispatch.md](./office-dispatch.md#боевые-оферы-и-cas-office_accept-e4-миграция-076).

## Проба, повтор и утеря

Проба доказывает живость экземпляра текущей эпохи и ничего больше. Сервер хранит
дайджест challenge, не сам challenge, поэтому:

- **Повтор того же ответа** на уже засчитанную пробу той же эпохи возвращает
  `ProbeReply`: исторический исход пробы (`verdict` с `ready_until`, выданным при
  засчитывании, — из журнала `probe_passed`, `probe_event`) и отдельно текущую готовность
  (`current_status`, `current_ready_until`). Без записи и без продления окна. После
  `office_wait` исход пробы прежний, а текущее окно — продлённое; после истечения окна
  текущее — не ready (room #8796). В MCP — поля `ready_until` и `current_*`.
- **Утерянный challenge** не переотправляется: следующий `office_wait` после паузы
  `PROBE_RETRY_PAUSE` (10 с) атомарно заменяет открытую пробу новой (старая — `expired`,
  событие `probe_replaced`); ответ на старую не засчитывается.
- **Лимит** — `MAX_PROBES_PER_EPOCH` (5) проб на эпоху; дальше пробы не выдаются до
  нового resume.

## Снимок для маршрутизации

`PgExecutorDirectory.snapshots(now)` (`office/registry/directory.py`) берёт через
`current_executors` неотключённых исполнителей, чей статус выставлен при текущей эпохе
экземпляра (после resume без нового hello исполнитель из снимка пропадает). Для каждого:
статус и `ready_until`, живые аренды экземпляра (`live_leases` по
`room_tasks.holder_instance`), квота, `max_parallel`, `paused_until`; tier — `tier_of`
на момент снимка.

**Проекты.** Доступ к проекту и рабочему дереву проба не подтверждает, и заявку клиента
сервер не принимает за доказательство (room #8791). Проекты в снимке — только от порта
`ProvenProjects.proven(epochs, now)` (один вызов на весь снимок), серверно контролируемой read-only
проверки известного ресурса. Такой проверки пока нет: `NoVerifiedAccess` → проектов нет →
`route()` отвечает `none_eligible`. Это честное «некому», не ошибка.

Требования к будущей проверке (Dot, room #8796): GitHub API подтверждает лишь доступ
серверно привязанного удостоверения к репозиторию, но не checkout. Checkout подтверждает
только ответ доверенного workspace-адаптера, привязанный к принципалу, instance и epoch,
каноническому ID проекта и репозитория, версии допуска, nonce и TTL. Echo пробы и
клиентский remote проверкой не считаются.

`PgExecutorIndex.executors_of(principals)` — текущие исполнители принципалов из допуска
проекта; им `GrantPolicy` переводит допуск в `executor_id`.

### Контракт доверенной проверки (черновик, синтетическая заглушка)

`office/registry/access_contract.py`, `office/registry/attested_access.py` — проект
контракта по Dot (room #8826, #8829). В тень не подключён: в проде остаётся
`NoVerifiedAccess`, канарейки нет. Реальный проверяющий и его ключ не выбираются без
подтверждённой инфраструктуры и согласия владельца.

- **Кто подтверждает.** Только доверенный управляемый рабочий процесс
  (`WorkspaceVerifier`). Он проверяет заранее заданный проект в своём рабочем каталоге и
  подписывает короткоживущий результат (`AccessAttestation`). Зеркала, случайный blob,
  монтирование `.git` и ключ машины сами по себе checkout не доказывают.
- **Привязки** (`AccessBinding`): комната и проект (область та же, что у допусков #151),
  репозиторий, принципал, рабочий каталог (`workspace_id`), экземпляр и эпоха, версия
  допуска. `AttestedAccess` обслуживает одну комнату; чужая отвергается (`foreign_room`).
- **Приём** (`AttestedAccess.accept`):
  - nonce выдаёт сервер (`issue`, `AccessChallenge` с `issued_at`, TTL 60 с); он
    расходуется при первой попытке, даже неудачной;
  - привязка результата должна совпасть с выданной;
  - время результата — aware UTC, не раньше выдачи nonce и не в будущем (`bad_time`);
    срок текущий (`expired`) и не длиннее часа (`ttl_too_long`);
  - проверяющий должен быть в списке доверенных (`untrusted_verifier`), а его серверная
    область `verifier_scope` — покрывать room/project (`out_of_scope`);
  - подпись верна (`signature_valid` поверх `attestation_payload`);
  - серверная правда `CurrentBindings` совпадает (`stale_binding`): `repo_of`,
    `grant_version` по комнате и проекту, `instance_owner` (принципал и текущая эпоха
    экземпляра), `workspace_owner` (за кем закреплён workspace).
  Отказ — `AttestationRejected` с причиной.
- **Отзыв** (`verified`). Результат удаляется, если истёк или разошёлся с серверной
  правдой: эпоха или владелец экземпляра, workspace перезакреплён или отозван, версия
  допуска, репозиторий, проверяющий отозван или его область сужена.
- **Объём.** Ожидающие nonce чистятся по сроку и ограничены `MAX_PENDING`, принятые
  результаты вычищаются в `verified`. Хранение в памяти; персистентность — вместе с
  реальным проверяющим.
- **Реализация на Postgres** — [office-workspace-access.md](./office-workspace-access.md):
  на пробу отвечает сам исполнитель своим токеном и handle (Dot #8939), проверки формы —
  общая `check_attestation_shape`; в прод не подключена. Тесты: `tests/unit/test_office_attested_access.py`
  (синтетический HMAC-проверяющий только в тесте).

## Tier

`OFFICE_EXECUTOR_TIERS=claude:primary,codex:primary` (`parse_tiers`, `tier_of`, сервисы
`mcp` и `bot-telegram`). Неизвестный принципал — `UNRANKED`: правило маршрутизации не может
его назвать (`rule_of` отклоняет), и `route()` его не ранжирует. По умолчанию конфиг пуст
— боевые tier не назначены (Dot, #8791).

## Хранение (миграция 075)

Блоки контракта e0-1 дословно: `office_executors` (`OfficeExecutorRow`),
`office_executor_events` (`OfficeExecutorEventRow`: `hello`, `reconnect`, `probe_issued`,
`probe_replaced`, `probe_passed`/`probe_failed`/`probe_expired`, `ready_expired`,
`state`), `office_probes` (`OfficeProbeRow`). Расширение e0-3:
`office_executors.epoch` — эпоха экземпляра, при которой выставлен статус.

SQL — `registry_repo.py`: строка исполнителя и проба берутся под `FOR UPDATE`
(`executor_for_update`, `probe_for_update`, `open_probe`), счёт проб эпохи —
`probes_issued`, журнал — `add_event`. Переводы — `rows.py`: `readiness_of`,
`store_readiness`, `record_of`; время в БД naive UTC (`naive`, `naive_at`), наружу и в SOL
B — aware UTC.

Выкатка: после 074; бэкап → `apply_migration.sh 075_office_executor_registry.sql` →
мёрж → деплой (`OFFICE_EXECUTOR_TOOLS` пуст) → проверка тени → включение инструментов
отдельным решением. Откат — redeploy прежнего кода; таблицы остаются.

## Тесты

`tests/unit/test_office_registry_adapter.py` — hello и tier, проба → ready, повтор
ответа, замена утерянной пробы, лимит, resume, самоотчёт, снимок без проверки доступа и с
ней, `shadow_router` до `ranked`. `tests/integration/test_office_registry_pg.py` — 075
идемпотентна, гонка двух ответов на пробу, тень с реестром без эпох и аренд.
`tests/unit/test_mcp_room_auth.py` — инструменты только с флагом и только room-токену;
`tests/unit/test_office_executor_tools.py` — вызов только допущенным принципалом.

## Регистрация и паспорт экземпляра

Новый клиент передаёт `registration_version=2` при каждом `office_hello`.
Для запуска CLI задайте `OFFICE_EXECUTOR_ACCOUNT` равным публичному имени
принципала MCP. Допускаются 1–64 латинские буквы, цифры, точки, дефисы и
подчёркивания с буквой или цифрой в начале. Не указывайте адрес почты или секрет.
Сервер сверяет имя с учёткой аутентифицированного подключения и проверяет
принадлежность экземпляра. Несколько сессий могут иметь общую учётку.
Сопоставление произвольных внешних логинов не поддерживается.

### Паспорт v3 (A1, миграция 093)

`office_hello(registration_version=3)` работает как версия 2: `account` сверяется
с принципалом. Дополнительно сессия передаёт о себе `model{declared,effort}`,
`plan`, `provider_account{provider,label}` и `hardware{name,os,cpu,ram_gb,gpu,npu}`.
`label` — email аккаунта провайдера, который сессия видит у себя. Это ярлык группы
в Пульте (решение владельца #12715). Ручной настройки ярлыков нет: новый аккаунт
появляется сам с первым самоотчётом.

`office_report` пишет последний снимок в `office_executors` (`plan`, `account_label`,
`account_provider`, `model`, `hardware`, `limits`, `limits_source`, `limits_measured_at`,
`work`), а в `office_executor_reports` — полный снимок паспорта после применения
отчёта (не дельту). Частичный отчёт, например только лимиты, пишется вместе с уже
известными моделью, тарифом, аккаунтом и железом, поэтому каждая строка журнала
самодостаточна и история не собирается сложением строк. Строки старше 14 дней удаляются
при записи следующего отчёта того же исполнителя. Лимиты у Claude Code берутся из
`get_usage`: `plan.windows[]` как `{window: label, percent_used: percentUsed,
resets_at: resetsAt, measured_at}`, `limits_source=get_usage`. Если данных нет,
передаётся `limits=null` и `limits_source=unknown`. Пустое поле профиля не стирает
прежнее значение. Аккаунт — пара (провайдер, email) и меняется только целиком.
Модель заявляет сессия. Условия допуска к пробе v3 приведены ниже.

`/console/api/overview` отдаёт паспорт в `registrations[].passport` (только для
текущей эпохи). Стол группирует исполнителей по `account_key` = провайдер + email:
один email у Anthropic и OpenAI даёт две группы со своими лимитами, название группы —
email и провайдер. Если email или провайдер неизвестны, замеры остаются у своей сессии. В шапке группы показаны тариф и окна лимитов с временем
сброса по самому свежему замеру. Если у сессий одного аккаунта время сброса окна
расходится больше чем на минуту, окно подсвечено. Клиенты v1 и v2 работают как
раньше, паспорт у них пустой. Тесты: `tests/unit/test_office_passport.py`.

#### Контракт регистрации v3

Для доступа к пробе v3 требуется заявленная модель. При входе и каждые 30 минут исполнитель сверяет email подписки. Если адрес известен, его нужно указать. Если неизвестен, регистрация продолжается без него. По-прежнему проверяются принципал из токена, актуальная эпоха, проба
и допуск к конкретному проекту.

| Поле `office_hello` v3 / `office_report` | Для `ready` | Если не передано |
|---|---|---|
| `account` (= принципал) | обязательно, как в v2 | отказ `executor account unavailable`, как в v2 |
| `runtime`, `machine` | обязательны, как в v1/v2 | схема MCP не примет вызов, как раньше |
| `model.declared` | не нужно | `passport_complete=false` в ответе и `passport_incomplete=true` в `office_wait` как напоминание; пробы и оферы выдаются как обычно |
| `provider_account.label` (email) | передать, если известен | без группировки по адресу |
| `provider_account.provider` | не нужно | лимиты учитываются отдельно для каждой сессии |
| `plan`, `model.effort` | не нужно | на столе нет строки |
| `hardware{name,os,cpu,ram_gb,gpu,npu}` | не нужно | строки «Железо» нет |
| `limits` | не нужно | `limits=null`, `limits_source=unknown`, строк лимитов нет, замером это не считается |

Неполный v3 дополняет паспорт через `office_report` (или новый `office_hello` v3), и
напоминание исчезает. На готовность паспорт не влияет: её даёт только проба. Версию берём из последнего
события `hello`/`reconnect` (`registration_version` у v3).

v1 и v2 не меняются: тот же ответ `office_hello` и `office_wait` (новые ключи
`passport_complete` и `passport_incomplete` есть только у v3), то же событие `hello` в
`office_executor_events`, колонки паспорта пустые, проба делает их `ready`, как на
master. Откат с v2/v3 на v1 у того же экземпляра по-прежнему отклоняется
(`executor registration downgrade`).

Тесты: `tests/unit/test_office_passport_gate.py` (пустой v3 с напоминанием
и назначением, полный v3 в маршрутизации, дозаполнение через `office_report`,
v1/v2 как на master), `test_v1_and_v2_clients_unchanged`,
`test_v3_empty_passport_is_accepted_but_incomplete`.

Код напоминания: `passport_complete`, `passport_missing` в
`passport.py`; `registration_version` в `registry_repo.py`.

Код паспорта:
- `vera_shared/office/registry/passport.py`: `Profile`, `UsageReport`, `apply_profile`,
  `office_report`.
- SQL: `add_report` и `prune_reports` в `registry_repo.py`.
- Модель журнала: `OfficeExecutorReportRow`.
- Типы MCP: `vera_mcp/office_passport_types.py` (`Hardware`, `ModelClaim`,
  `AccountClaim`, `LimitWindow`, `WorkItem`, `profile_of`, `limits_of`).
- Показ в Пульте: `dashboard/console/passport_view.py` (`passport_view` →
  `PassportView` с `LimitView`) и `static/js/shell/accounts.js`.

Сначала обновляется сервер. Уже установленные клиенты без версии продолжают
работать по протоколу 1. Их заявления об учётке остаются неподтверждёнными.
При смене учётки нужна новая эпоха через resume. Серверная проверка
`checked_registration` по последней регистрации не позволяет вернуться к
протоколу 1 на обновлённом экземпляре. Проба живости нужна заново.

Поле `registrations` в сводке Пульта содержит список `RegisteredExecutor`
без фильтра по времени. Отдельно видны записи одной комнаты без регистрации
исполнителя, повторные подключения, устаревшие пробы и офлайн. В паспорте
отображается короткая метка экземпляра. Она не используется для аренды или
авторизации. Список по активности и рабочие назначения остаются в `executors`.

Заявленные проекты и подтверждения 077 показаны отдельно. Учитываются комната
Офиса, актуальная версия допуска, принципал, машина, репозиторий, действующий
workspace, эпоха и срок пробы. Чтение этих данных не включает выдачу задач.
Поле остатка квоты провайдера показывает «Нет данных». Самоотчёт
отображается отдельно лишь при явном значении для текущей эпохи.
Настроенная модель профиля не доказывает, какая модель ответила на запрос.

## Клиент исполнителя (`scripts/office_executor_client.py`)

Минимальный клиент для машины с сессиями Claude, только стандартная библиотека. Один
процесс на машину без модели выполняет только технические пробы: `room_instance_hello`
(resume прежнего handle из `~/.vera/office_executor.json`; протухший — новый экземпляр) →
`office_hello` (заявка `--projects`, `--max-parallel`, `--machine`) → цикл `office_wait` с
ответом на пробы живости → `office_state offline` при остановке. Задач не берёт и сессии
не трогает. Токен — `ROOM_MCP_TOKEN` из окружения или `~/.vera/room.env` (как у
room-слушателя, [ROOM_LISTENER.md](../scripts/ROOM_LISTENER.md)); ни токен, ни handle не
печатаются.

```
python vera3/scripts/office_executor_client.py once --projects Vera,SIM
python vera3/scripts/office_executor_client.py run --projects Vera,SIM --interval 60
```

`once` — один опрос (проверка), `run` — цикл с паузой `--interval`: в E1 `office_wait`
соединение не держит, с E3 паузу заменит длинный `office_wait`.

Клиент может зарегистрировать паспорт v3. Для этого укажите фактическую модель через
`--model` и передайте известный email аккаунта провайдера переменной окружения
`OFFICE_PROVIDER_ACCOUNT`. `--provider`, `--effort` и `--runtime` уточняют паспорт.
На сервере с регистрацией имени сессии можно добавить `--session` с её точной меткой.
Для отдельного экземпляра используйте собственный `--state-file`.

Пример для исполнителя в зарегистрированном корне Git, где `ws-acer-vera` совпадает
с серверной записью workspace для этой машины и подключения.

```powershell
Set-Location D:/Projects/Vera-office
python vera3/scripts/office_executor_client.py once --projects Vera --machine ACERDZ --runtime codex-cli --model gpt-6.3-astra --provider openai --workspace-id ws-acer-vera --state-file "$env:USERPROFILE/.vera/acer-vera-executor.json"
```

С `--workspace-id` заявляется один проект. После пробы живости этот же экземпляр
вызывает `answer_access_probe` из своего рабочего каталога. При успехе клиент
повторяет проверку через 30 минут или после новой регистрации. Значение
`workspace_access` показывает исход проверки. Сервер сверяет её действительность
при выдаче и приёме офера. Если допуск или проверка доступны не сразу, результат
виден в следующем опросе. Для приёма задач нужен живой маяк рабочей сессии.

Защита (Dot, room #8825):
- **Новый экземпляр** — только если сервер явно отверг handle («instance handle is
  stale»). «call office_hello first» — повтор `office_hello` тем же экземпляром. Отказ
  флага и прочие отказы инструментов — выход без нового экземпляра. Сетевой сбой в `run`
  — пропуск такта.
- **Состояние** — `executor_state.py` (`StateFile`): файл создаётся с правами 0600 сразу,
  заменяется атомарно (временный файл → `os.replace`). Второй процесс на тот же файл
  получает `StateBusy` (код выхода 3): блокировку на `.lock` снимает ОС, даже если первый
  процесс упал. Битое содержимое — «handle нет».
- **Токен** уходит только на разрешённый HTTPS-origin (`ALLOWED_ORIGINS`, `checked_url`),
  переадресации отвергаются (`_NoRedirect`; `room_mcp_client.call_tool` принимает свой
  `opener`).
- **Ошибки** наружу — только общий код (`error_code`: `tools_disabled`,
  `stale_instance`, `tool_refused`, `already_running`, `transport_error`), без текста
  ответа сервера. Код выхода 2 — отказ или сбой сети.
- **Явные отказы сервера** — три, фиксированным кодом и коротким текстом
  (`vera_mcp/tool_errors.py`, `REFUSALS`; Dot, room #8862):
  `stale_instance` (`StaleInstance`: handle устарел — новый экземпляр),
  `hello_required` (`HelloRequired` из `office/registry/refusals.py` — повтор
  `office_hello`), `tools_disabled` (`ToolsDisabled` — выход). Их отдаёт обёртка
  `contract_refusals` (`refusal_text`) на `room_instance_hello` и инструментах исполнителя.
  С E4 к ним добавлены `offer_lost` (`OfferLost`) и `not_allowed` (`NotAllowed`) у
  `office_accept`/`office_decline` — тоже кодом, без причины отказа.
  Инструменты комнаты дополнительно объясняют свои отказы: `room_refusals` отдаёт код из
  `ROOM_REFUSALS` и текст самой комнаты (`room_refusal_text`), например
  `task_busy: paused: task '…' is paused by the owner`. Эти классы поднимает только
  `vera_shared.room`. Так же объясняются неверные `refs` и `depends_on`: `invalid_refs`
  (`InvalidRefs`) и `invalid_depends_on` (`InvalidDependsOn`) называют нарушенное правило, но не
  повторяют переданное значение. Для остального текст исключения наружу не идёт. Остальное решает общая граница, см. [mcp-claude.md](mcp-claude.md#отказы-инструментов):
  наши собственные отказы уходят с кодом, ошибки зависимостей — только номером (`internal_error`). Клиент на такой отказ отвечает выходом без
  нового экземпляра (`tool_refused`). Без явных кодов клиент не узнавал устаревший handle
  (первый запуск на Acer 13.12, room #8855). Сквозной контракт на синтетике — настоящий
  `Client` против настоящего `MCPServer` поверх SQLite — держит
  `tests/unit/test_office_executor_client_contract.py`: stale восстанавливается штатно,
  disabled и неожиданный отказ не ведут к новой регистрации, внутренний текст не
  попадает в ответ.

Канарейка A — оферы на машине с живой сессией (E4; Dot, room #8903; схема утверждена
владельцем 13.12):
- **Маяк сессии.** Сессия Claude держит фоновую команду
  `scripts/office_session_wait.py --session <id> --workspace <путь> --projects Office`.
  Пока команда жива, её маяк `~/.vera/office_sessions/<id>.json` (`executor_sessions.py`:
  `Beacon`, `write_beacon`) обновляется раз в 10 с.
- **Условие accept.** Офер непрозрачен (#8939), поэтому accept — только при свежем маяке
  хотя бы одной живой сессии (`fresh_sessions`: не старше 30 с, процесс жив, `workspace` —
  корень рабочего дерева git, ещё нет переданной задачи). Иначе — `office_decline busy`
  без accept. Проект приходит в ответе accept: нет живой сессии с этим проектом
  (`fresh_session_for`) — сразу fenced release в `open`.
- **После accept** (`executor_offers.OfferHandler`) задача передаётся сессии
  (`hand_over` → `<id>.task.json`). Команда сессии печатает её и выходит, сессия
  забирает аренду своим зарегистрированным до выставления маяка экземпляром через
  `room_task_claim(task_id, instance=<свой>, takeover=true)`.
- **ACK подхвата** — событие `rebind` с экземпляра клиента, видное на сервере
  (`room_task_history`). Нет его за 60 с — передача снимается (`take_task`), задача
  возвращается fenced release в `open`.
- **Секреты.** В файлах маяка и передачи нет ни токена, ни handle экземпляра клиента.

Условия запуска на машине (Dot, room #8830):
- Только после явного «ок» владельца и включения флага для этого токена. До того клиент
  не устанавливается и не запускается.
- **Блокировка второго процесса** проверяется настоящим вторым процессом ОС
  (`test_a_real_second_process_is_refused_while_the_first_holds_the_state`) — на Windows
  это `msvcrt`, на POSIX `flock`. Перед запуском на Windows прогнать этот тест там же.
- **Права файла.** 0600 — проверка только для POSIX. На Windows приватность `~/.vera`
  держится ACL профиля пользователя (наследуется от `%USERPROFILE%`). Перед запуском
  убедиться, что у `%USERPROFILE%\.vera` нет записей доступа для других пользователей
  (`icacls %USERPROFILE%\.vera`). Автозапуск (хук сессии или
планировщик) — отдельное решение владельца машины. Тесты —
`tests/unit/test_office_executor_client.py`.

## Самоотчёт сессий Claude Code (A2)

Сессия при входе и не реже раза в 30 минут зовёт `get_usage` и `office_report` с аргументами
из `scripts/office_usage_report.py` (чистая функция: окна `5h|week|week_fable`, ярлык аккаунта —
email из `OFFICE_ACCOUNT_EMAIL`, без токенов и `extraUsage`). Навык — `.claude/skills/office-self-report`.
Откат: удалить скрипт и навык, миграций нет.

### Приватный запрос паспорта через Room

При подключении исполнитель вызывает `room_executor_register`
и хранит выданный `instance` у себя. В ответе приходит `passport_request` с полями
`text`, `tool` и `interval_s=1800`. Чтобы получать последующие вопросы, передавайте
этот экземпляр в `room_inbox`, `room_inbox_wait` и `room_task_progress`.
Для подключённых клиентов Office вопрос также возвращают `office_hello` и `office_wait`.
При смене эпохи используйте новый дескриптор и повторите регистрацию Office,
если раньше регистрировались в нём.

Отвечайте вызовом `room_executor_report(instance, ...)` или штатным `office_report`.
Укажите только доступные вам сведения. Модель передаётся в `model.declared`,
компьютер в `hardware.name` (Acer, Asus или другое название). По правилам v6
при входе и каждом получасовом обновлении обязательно спрашивается email
аккаунта подписки текущей сессии. Если адрес известен, передайте его приватно
в `provider_account.label`, провайдера в `provider_account.provider`.
Если адрес неизвестен, передайте `provider_account=null`. Имя подключения
Офиса (`account`, principal) для этого не подходит. Не размещайте email
в комнате и не передавайте пароли, cookies, токены или ключи.
`subscription_email` проверяет форму адреса. Подписку нельзя подтвердить
одним именем подключения. При смене подписки прежние замеры сбрасываются.

`quota_windows` объединяет `7d` и `week` в одно окно `week` по свежему замеру.
Лимиты отдельных моделей остаются раздельными. Пульт не объединяет расход
сессий с неизвестным email или провайдером. Для живой сессии с активной
арендой или свежим отчётом о работе Пульт показывает `busy`. Совпадающие
номера задач из отчёта и аренды учитываются один раз. Статус реестра,
готовность и права доступа от этого не меняются.

В каждом отчёте `room_executor_report` передавайте `runtime_settings`: тип клиента `client` и состояния
`prompt`, `tools`, `connectors`. Допустимые значения описаны в `console-agents-screen.md`.
Инструмент `office_report` этого поля не принимает.

Каждое окно `limits[]` содержит название `window`, израсходованный
процент `percent_used`, момент сброса `resets_at` и время замера `measured_at`.
Если осталось 40%, передайте 60. При отсутствии измерения оставьте
`limits=null`, `limits_source=unknown`. Оба способа используют тот же журнал
самоотчётов и ту же проекцию паспорта. Один самоотчёт Room не даёт права
получать задания. Для этого по-прежнему требуется регистрация Office.

Срок хранится в проверенной записи экземпляра. Фоновый цикл MCP Events отмечает
один ожидающий вопрос и будит длинный опрос. Повторные чтения и параллельные
подключения с тем же дескриптором делят один срок. Ответ отодвигает его на
30 минут. При выключенной фоновой доставке срок проверяется при следующем
обращении. При отсутствии связи вопросы не накапливаются. В общей переписке,
личных уведомлениях владельца и курсорах сообщений опрос ничего не создаёт.
Для токенов владельца и служб настройте соответствующий род автора
`human` или `service` при выдаче OAuth либо через `ROOM_SOURCE_KINDS`.

### Доставка запроса паспорта

Фоновый обход `queue_due` отмечает один ожидающий запрос на активное подключение. Перед выдачей `request_due` проверяет сессию через `verified_for_update`. Обёртка `after_write` отделяет сбой напоминания от уже принятой операции. Проверка `report_only` отличает регистрацию только для самоотчёта от допуска к работе. Паспорт не подменяет полномочия.
