# Офис v2 — исполнители брокера на сервере (вариант D, черновик)

Решение владельца 13.12: основной путь «задача взята за 15 с без человека» — subscription-
воркеры AIbroker (`agent:claude`, `agent:codex`), которые сами становятся исполнителями
Офиса на сервере. Автономный агент на ноутбуке не делается. Условие Dot (room #8903):
«D — отдельный профиль с минимальными правами и своими доказательствами, не общая
папка/ключ; готовность пока не доказана». По умолчанию запуск выключен. Проверки используют синтетического брокера.

Парный черновик в репозитории брокера — ветка `feat/agent-executor-profile` (профиль
`agent-executor`: постоянный рабочий каталог на проект, клон по удостоверению
репозитория из конфига сервера, явный список инструментов, событие `workspace.ready`,
`GET /v1/agent/executor/capacity`).

Код — `shared/vera_shared/office/executors/`.

## Флаг и принципалы

`OFFICE_BROKER_EXECUTORS` (`broker_config.py`: `parse_workers`, `configured_workers`,
`BrokerWorker`) — записи `broker-claude=claude:<model>@<account>[/n]` через запятую. Модель
обязательна: точное имя, разрешённое политикой проекта брокера (например `claude-sonnet-5-5`,
без `claude-sub/`). Прогон без модели брокер отвергает 403, поэтому запись без неё не
запускает ни одного исполнителя, а бот при старте пишет ERROR в журнал. Принципал
обязан начинаться с `broker-`: он не совпадает с клиентскими `claude`/`codex`, и у
него свои tier (`OFFICE_EXECUTOR_TIERS=broker-claude:primary`), допуски
(`set_project_grants(..., principals=["broker-claude"])`) и отзыв. Флаг читается на
каждом такте: пусто — ни регистрации, ни клиента брокера; снятая запись останавливает
исполнителя (`BrokerExecutor.stop`: прогоны отменяются, задачи возвращаются `open` с
чекпоинтом, статус `offline`). `n` — `max_parallel`, не больше 4.

## Проверка доступа к проекту: `OFFICE_BROKER_PROJECT_ACCESS`

`broker_config.py`: `parse_access_mode` (`AccessMode`), `configured_access`. Значения:

- `none` (по умолчанию, и пустое значение) — `NoVerifiedAccess`: accept отвечает
  `not_allowed`, прогон не ставится. Так в проде.
- `attested` — `PgProjectAccess(ACCESS_ROOM)` (`ACCESS_ROOM = "main"`,
  [office-workspace-access.md](./office-workspace-access.md)) и проверки `WorkspaceChecks`.
  Статического импорта нет: класс грузится лениво через `importlib`
  (`ACCESS_MODULE` = `vera_shared.office.registry.pg_project_access`, `ACCESS_CLASS` =
  `PgProjectAccess`). В сборке без этого модуля `configured_access` бросает
  `RuntimeError` — старт падает громко, а не уходит молча в `NoVerifiedAccess`.
- Любое другое значение — `ValueError` при старте.

Флаг читается один раз — при создании `BrokerExecutors` (и `BrokerExecutor` без явного
`access`), а не на каждом такте: смена требует рестарта. Включение `attested` —
отдельное решение владельца после влития проверяющего.

## Поток

`BrokerExecutors` (`broker_runner.py`) — цикл: `reconcile` по флагу, затем `tick`
каждого `BrokerExecutor` (`broker_adapter.py`). Всё — вызовы сервисов в процессе, без MCP:

1. `register` — `register_instance` (экземпляр аренды под принципалом `broker-*`) и
   `office_hello` (`runtime=aibroker-claude`, `machine=server`, заявка проектов — из
   ёмкости брокера; заявка в снимок не идёт).
2. `tick` → `office_wait`. На пробу живости исполнитель отвечает challenge только если
   брокер сейчас отвечает (`capacity`); недоступный брокер — проба без ответа, ready нет.
   Устаревший handle (`StaleInstance`) — новый экземпляр; `HelloRequired` — повтор hello.
3. Офер → `consider`. Офер непрозрачен (id и эпоха, Dot #8939), поэтому до accept задача
   не читается, а `capacity_decline` сверяет только свободный слот брокера:
   - профиль выключен (`enabled: false`, сейчас так отвечает `agent:claude`) —
     `office_decline other`. Повторов не больше, чем раундов офера в эпохе;
   - свои прогоны заняли `max_parallel` или у брокера `free == 0` — `busy`, а если при
     этом `waiting_quota > 0` — `quota`;
   - среди незанятых проектов брокера нет ни одного из `OFFICE_DISPATCH_CANARY` — `busy`:
     брокер не различает занятый и ненастроенный проект;
   - прошлый прогон упёрся в квоту — `quota` до срока `not_before` (`quota_until`, без
     понятного срока 15 минут). Офис такой прогон отменяет, и ёмкость брокера лимит уже не
     показывает. Срок хранится в памяти исполнителя;
   - сам запрос ёмкости отказан — `refusal_decline` по коду `BrokerRefused`: 503
     (`disabled`) и 403 (`not_allowed`) — `other`, как выключенный профиль (кода
     `disabled` в `office_decline` нет, а `busy` соврал бы, что профиль просто занят),
     429 — `quota`, недоступность и прочее — `busy`.
   Обе функции — `broker_decline.py`. Проба при отказе ёмкости остаётся без ответа и
   истекает на сервере сама (`PROBE_TTL`): ready не выставляется.
   Иначе — тот же CAS `office_accept` (`access` — порт `ProjectAccess`; по умолчанию
   `NoVerifiedAccess`, то есть `not_allowed`, и прогон не ставится; `attested` — см.
   `OFFICE_BROKER_PROJECT_ACCESS`). Только после accept
   задача читается `offered_task` (`broker_repo.py`, `OfferedTask`). Проекта нет в
   `projects` профиля — сразу fenced release в `open` с чекпоинтом. Так бывает, только если
   в канарейке несколько проектов и свободна лишь часть: офер не называет проект.
   Этому же экземпляру карточка больше не предлагается (`earlier_acceptors`).
4. После accept — прогон брокера (`BrokerRunRequest`, промпт `task_prompt`,
   `idempotency_key = office:<room>:<task>:<fencing>`: повтор не ставит второй прогон).
   Отказ брокера — сразу fenced release `open` с чекпоинтом.
5. `pump` → `pump_run` (`broker_runs.py`, `ActiveRun`, `LeaseHolder`): события прогона
   переводятся `progress_text` (`broker_progress.py`) в `room_task_progress` (`report`)
   — старт, рабочий каталог и коммит, инструменты, файлы, ожидание квоты. Текст модели
   (`message.delta`) и `usage` в задачу не идут. Аренда продлевается heartbeat раз в
   треть `LEASE_S` (900 с). Каждая запись — под `held_row` с instance и fencing.
6. Конец (`outcome_of` → `RunOutcome`, `checkpoint_note`, `release_run`):
   - `failed`, `timed_out`, `cancelled`, прогон без терминала — release `open`;
   - `run.waiting_quota` — прогон отменяется и release `open`: задача уходит другому
     исполнителю, а не ждёт сброса квоты;
   - `completed` — release `blocked` с итогом в чекпоинте: результат ждёт проверки DOT,
     исполнитель сам ничего не сливает и карточку не закрывает. Если брокер отправил ветку
     (`workspace.published`), чекпоинт начинается со ссылки на PR, см. «Ветка и PR».
     Итог прогона хранится до удачного release (`settled`): сбой при открытии PR или записи
     в базу повторяет завершение, а не прогон. Второй PR и второй запрос не создаются.
   Если карточка ждёт решения владельца, вместо `open` ставится `blocked`.
   Карточку с `delegated_attestation` исполнитель брокера не получает: `_still_eligible`
   отсекает её при офере и в accept, а заверить можно только свободную карточку. На случай
   нарушения этого правила прогон всё равно завершается один раз: незаконченный отменяется,
   карточка возвращается в `open` с итогом в заметке, автоподбор её не выдаёт.
   Потерянная аренда (`StaleLease`) — прогон брокера отменяется, в задачу ничего не пишется.
   Тихий прогон без событий в задачу не пишет и `StaleLease` бы не увидел, поэтому
   `pump_run` на каждом такте до чтения событий сверяет аренду `lease_held` — тем же
   `held_row` (principal, instance, epoch, fencing, `lease_until`). Истекла аренда или
   задачу взял другой держатель с бо́льшим fencing — прогон отменяется сразу (один
   `cancel`, WARNING в журнал), снимается с учёта, в задачу ничего не пишется.

## Ветка и PR

После успешного прогона брокер отправляет правки новой веткой `office/<project_key>/run-<id>`
и сообщает её событием `workspace.published`. В задание исполнителю входят заголовок, `next_action` и заметка
карточки (`broker_prompt.py`: `task_prompt`). Перед ними стоят `WORKSPACE_RULES`: в каталоге прогона нет `.git`,
поэтому исполнитель не пользуется git и не делает коммитов. Итоговые файлы брокер отправляет
одним коммитом.

Репозиторий может быть публичным, поэтому сообщение коммита, заголовок и текст PR
(`broker_public.py`: `publish_message`, `pull_request_body`) не содержат текста карточки.
Номер карточки агенты выбирают сами, в нём может быть имя или личная тема. `public_ref`
пропускает только номера, созданные Офисом (`vb-<uuid>`, `<uuid>`, `vera-inbox-<число>`), а
остальные заменяет на `ref-<12 знаков sha256>`. Настоящий номер и ссылка на PR есть в карточке
и в запросе на выпуск. Содержимое самих правок не проверяется: это делает ревью.

`broker_pr.py`: `open_pull_request` открывает PR в базовую ветку из `workspace.ready` и
возвращает `PullRequest` (`url` или `reason`). Репозиторий берётся из `github_repos`.
После обрыва связи, 422 или 5xx PR мог уже появиться, поэтому открытый PR ищется по ветке.

- `OFFICE_BROKER_GITHUB_REPOS` — `ключ_проекта=владелец/репозиторий` через запятую;
- `OFFICE_GITHUB_TOKEN_FILE` — файл токена с правом Pull requests: Read and write. По
  умолчанию `/run/secrets/vera/office-github-token` (только чтение, владелец — uid 10001).
  На сервере это каталог `OFFICE_SECRETS_HOST_DIR`, по умолчанию `/var/www/vera3-secrets`.
  Внутри `/var/www/vera3` его держать нельзя: выкат делает `rsync --delete`.

Без токена или репозитория ветка остаётся отправленной, а чекпоинт называет её и причину:
`token_missing`, `repo_unmapped`, `github_unavailable`, `github_bad_answer`, `github_http_<код>`,
`internal_error` или `executor_stopped`. Токен и ответ GitHub в журнал не пишутся.

Строка о правках в заметке (`publication_line`) всегда называет ветку и полный SHA (`full_sha`).
Если брокер не смог отправить ветку (`error_class`), она начинается с «ПРАВКИ НЕ ОТПРАВЛЕНЫ в
GitHub», хотя сам прогон `completed`. Карточка остаётся `blocked`, PR и запроса на выпуск нет, а
квитанция прогона записывается как неуспешная. `workspace_path_refused` значит, что правки
затронули `.github/` или создали вложенный git-репозиторий: не отправлена ни одна правка.

## Запрос на выпуск

После открытия PR `request_release` (`broker_release.py`) отправляет в комнату один адресный
запрос со ссылкой на PR, номером карточки и полным SHA. `message_id` постоянен для прогона,
поэтому повтор не создаёт второго сообщения. Получатель (`release_owner`) — принципал комнаты из
`OFFICE_BROKER_RELEASE_OWNER`, например `claude-duet`. Принципал `broker-*` не принимается.
Он берёт карточку, сдаёт PR в ОТК и сливает после вердикта. Проверяет не он сам: в ОТК
проверяющий обязан отличаться от держателя. Автоматического слияния нет.

`owner_live` требует зарегистрированный экземпляр с указанной моделью, который недавно был на
связи (`pm_models.profiles`). Если получатель не задан, не на связи или запись не подтвердилась,
заметка карточки прямо говорит об этом. Запрос позже сам не повторяется: карточку `blocked`
нужно передать вручную.

## Порт брокера

`broker_port.py`: `BrokerJobs` (`capacity`, `submit`, `events`, `cancel`),
`BrokerCapacity`, `BrokerRunRequest`, `BrokerEvent`, `BrokerEvents`, `BrokerRefused`
(только код: busy/quota/not_allowed/no_repo/disabled/unavailable). `workspace_check`
возвращает `WorkspaceCheck` — см. «Доказательство доступа к проекту».

`HttpBrokerJobs` (`broker_http.py`) ходит в `/v1/agent/runs` брокера с
`profile=agent-executor` и `project_key`, а не в `/v1/jobs`: у прогона есть журнал
событий (`/v1/agent/runs/{id}/events`), у чатового `/v1/jobs` его нет. Ключ —
`OFFICE_BROKER_EXECUTOR_KEY`, отдельный проект брокера только со scope `llm:agent` и
разрешённым профилем; общий `BROKER_PROJECT_KEY` Веры не используется. URL —
`OFFICE_BROKER_URL`, только https, без переадресаций. Коды ответа → отказ —
`refusal_for` (403 not_allowed, 409 busy, 422 no_repo, 429 quota, 503 disabled); ни ключ,
ни текст ответа в журнал и в отказ не попадают.

## Доказательство доступа к проекту

Проверка идёт до прогона и без модели (`broker_access.py`, `WorkspaceChecks`), только при
`OFFICE_BROKER_PROJECT_ACCESS=attested`. `poke` на такте исполнителя запускает `refresh`
отдельной задачей не чаще раза в 30 с, `close` останавливает её вместе с исполнителем. Для
каждого проекта канарейки, чьё подтверждение отозвано или истечёт в ближайшие 15 минут:

1. Принципал есть в текущем допуске проекта (иначе `not_granted`), и владелец завёл для него
   ровно одну живую запись workspace на машине `server` (`live_workspace_id`, иначе
   `no_registered_workspace`). В обоих случаях брокер не вызывается.
2. `PgAccessProbes.issue` выдаёт одноразовый nonce на 60 с и сам заполняет `AccessBinding`.
3. `POST /v1/agent/executor/workspace-check` брокера (`workspace_check`): `capability`,
   `project_key`, `nonce`. Брокер обновляет каталог своим ключом и возвращает `project_key`,
   `repo`, `branch`, `local_head`, `remote_head`, `nonce`.
4. `check_problem` сверяет nonce, проект, репозиторий с записью владельца и то, что оба
   полных SHA совпадают. Иначе `wrong_nonce`, `wrong_project`, `wrong_repo`, `stale_checkout`.
5. `PgAccessProbes.answer` ещё раз сверяет серверную правду и хранит результат 45 минут
   (предел контракта — час). Обновление — за 15 минут до срока.

Отказ брокера или несовпадение сразу снимает прежнее подтверждение (`forget_project_result`),
следующая попытка через 2 минуты. Исключение — проверка не проводилась: 409 (каталог занят
прогоном) и 429 (не чаще раза в 10 с на проект, в том числе для двух исполнителей). Тогда
прежнее подтверждение живёт до своего срока. Смена эпохи, версии допуска, workspace или машины
отзывает результат при чтении (`binding_holds`). Нет подтверждения — нет офера и accept.
Записи workspace и допуски проверка не создаёт. Исход меняется — в журнале строка
`workspace check of <проект>: <код>`.

### Что включает владелец

1. На брокере: профиль `agent-executor` с репозиторием в `AGENT_EXECUTOR_REPOS`, deploy key,
   `project_ids` проекта ключа Офиса, разрешённая модель, версия с `workspace-check`.
2. Настройки Офиса, `<project>` совпадает с ключом в `AGENT_EXECUTOR_REPOS`:

```
OFFICE_DISPATCH=shadow
OFFICE_DISPATCH_CANARY=<project>
OFFICE_EXECUTOR_TIERS=<прежние записи>,broker-codex:primary
OFFICE_BROKER_EXECUTORS=broker-codex=codex:<model>@<account>
OFFICE_BROKER_PROJECT_ACCESS=attested
OFFICE_BROKER_URL=https://<брокер>
OFFICE_BROKER_EXECUTOR_KEY=<отдельный ключ>
OFFICE_BROKER_GITHUB_REPOS=<project>=<owner>/<name>
OFFICE_BROKER_RELEASE_OWNER=<принципал>
```

3. Допуск. `set` заменяет весь список, поэтому сначала `show` и затем все прежние принципалы:

```
docker exec vera3-bot-telegram python -m vera_shared.office.routing.grants_cli \
    show --project <project>
docker exec vera3-bot-telegram python -m vera_shared.office.routing.grants_cli \
    set --project <project> --principals <прежние>,broker-codex --by <кто> --reason "…"
```

4. Tier исполнителя входит в действующее правило `default` (`grants_cli rule`).
5. Запись workspace. Машина всегда `server`, путь — каталог проекта на брокере:

```
docker exec vera3-bot-telegram python -m vera_shared.office.registry.access_workspaces_cli \
    register --workspace aibroker-codex-<project> --project <project> --repo <owner>/<name> \
    --principal broker-codex --machine server \
    --path /var/lib/aibroker/executor-workspaces/<project> --by <кто> --reason "…"
```

6. Пересоздать `mcp` и `bot-telegram` с новым `.env` и дождаться `workspace check of <project>: ok`.

Отключение: `access_workspaces_cli revoke` или пустой `OFFICE_BROKER_EXECUTORS`. Отозванный id
повторно не регистрируется, для новой записи нужен другой, например `aibroker-codex-<project>-2`.

### Событие workspace.ready

Рабочим каталогом управляет брокер. Событие прогона
`workspace.ready` (`project_key`, `head_sha`, `branch`) переводится `evidence_from` в
`WorkspaceEvidence` (принципал, экземпляр, эпоха, `workspace_id_of` =
`aibroker-<claude|codex>-<project>`, в форме `WORKSPACE_RE`) и отдаётся
`WorkspaceEvidenceSink`. `binding_for` строит из него `AccessBinding` контракта
([office-registry-adapter.md](./office-registry-adapter.md#контракт-доверенной-проверки-черновик-синтетическая-заглушка)).

Само событие доступом не является: оно не подписано и не привязано к nonce сервера.
Доступ даёт только проверка выше, событие остаётся справкой. По умолчанию — `DiscardEvidence`
и `NoVerifiedAccess`.

## Подключение в bot-telegram

`bot_telegram.office_broker` запускает цикл рядом с диспетчером при
`OFFICE_DISPATCH=shadow`, непустой `OFFICE_DISPATCH_CANARY` без personal и family,
основной комнате main и явных настройках исполнителей. Нужны
`OFFICE_BROKER_PROJECT_ACCESS=attested`, отдельный ключ, URL HTTPS, неповторяющиеся
пары профиля и аккаунта и `OFFICE_EXECUTOR_TIERS`. Каждый исполнитель должен
входить в активное правило default и иметь допуск хотя бы к одному проекту
из списка. Новые переменные окружения применяются после перезапуска сервиса.

Работает одна копия под сеансовой блокировкой PostgreSQL. Требуется соединение
с привязкой к сеансу, без прокси в режиме пула транзакций. Бот повторяет попытку
занять освободившуюся блокировку через 30 секунд. При остановке он отменяет
известные прогоны до закрытия соединения. После аварийного завершения процесса
нужно сверить оставшиеся прогоны на стороне брокера. Их список хранится в памяти.
Если отправку или отмену не удалось подтвердить, в карточке нужна ручная сверка.

Проверка доступа к рабочей папке для текущего экземпляра и эпохи остаётся
обязательной. Подключение цикла не выдаёт таких прав и не подписывает события
брокера. Без подтверждения `PgProjectAccess` рабочую задачу взять нельзя.
Отдельного поиска по очереди нет. Принимаются только адресные предложения.

## Что нужно решить владельцу до включения

- Проект брокера для `OFFICE_BROKER_EXECUTOR_KEY` (scope `llm:agent`, профиль разрешён
  только ему) и ключ в `.env` сервера.
- Удостоверение репозитория на стороне брокера (по имени из конфига брокера, своё на
  каждый репозиторий, только чтение или push в ветки — решение) и сетевой выход
  воркеров брокера к GitHub — см. парный PR брокера.
- Tier и допуски принципалов `broker-claude` / `broker-codex`.
- Точную модель каждого исполнителя, разрешённую политикой проекта брокера.
- Кто выпускает готовые PR: `OFFICE_BROKER_RELEASE_OWNER`.

## Тесты

`tests/unit/test_office_broker_executor.py` (SQLite, фейк `tests/office_broker_fake.py`):
отдельный принципал и tier, проба → ready только при живом брокере, accept при ёмкости и
один прогон, decline busy/quota/no_repo, отказ ёмкости 503 → decline `other`, а не `busy`, `NoVerifiedAccess` не даёт прогона, события →
progress и свидетельство рабочего каталога, перехваченная аренда → отмена прогона без
записи, тихий прогон после истечения или перехвата аренды → одна отмена на следующем
такте без записи и без второго прогона, сбой/квота/завершение → fenced release с чекпоинтом, отказ брокера → задача
возвращается, пустой флаг — ничего, снятие флага — offline;
`OFFICE_BROKER_PROJECT_ACCESS`: по умолчанию `NoVerifiedAccess`, разбор значений,
`attested` грузит класс лениво, без модуля — `RuntimeError` при создании цикла.
`tests/unit/test_office_broker_publication.py` — нейтральный текст коммита и PR, поиск PR после
обрыва и 422, запрос на выпуск без повторов, сбой release и PR без второго прогона, остановка
во время открытия PR, ветка не отправлена.
`tests/unit/test_office_broker_access.py` — доступ только после проверки, чужой репозиторий,
просроченный nonce, отказ брокера, смена эпохи, допуска, workspace и машины.
`tests/unit/test_office_broker_http.py` — HTTP-клиент на `httpx.MockTransport` и перевод
событий.
