# MCP-хаб: один вход для агентов

`https://dima.veranda.my/hub/mcp` — один MCP-сервер (Streamable HTTP,
stateless, JSON-ответы), за которым стоят все серверные MCP-соединения
владельца, разложенные по проектам. Агенты (Claude, Dot, Codex, будущие
персонажи) подключают только его; каждый видит лишь то, что ему разрешено.
Админка — `https://dima.veranda.my/hub` (только владелец).

Инвентаризация, с которой хаб начинался: [mcp-inventory-2026-11-27.md](./mcp-inventory-2026-11-27.md).

## Где живёт и почему отдельным сервисом

Хаб — отдельный контейнер `vera3-mcp-hub` (`services/mcp-hub`, пакет
`vera_hub`, хост `127.0.0.1:8008`), а не третий «мир» внутри `vera3-mcp`:

- **Изоляция отказов.** Хаб держит исходящие соединения к чужим серверам и,
  при необходимости, stdio-процессы. Зависший апстрим, утечка памяти в
  дочернем процессе или перезапуск хаба не задевают комнату агентов и личную
  память — у них свой процесс, свой лимит памяти, свой рестарт.
- **Лёгкость.** Хаб не тянет mcp SDK: сервер и клиенты протокола — свой
  тонкий JSON-RPC на starlette + httpx (`mem_limit: 192m`). Поведение
  полностью под контролем: фильтр `tools/list` по правам агента нужен на
  каждый запрос, а высокоуровневый сервер SDK держит один общий список.
- **Своя граница секретов.** Ключ расшифровки секретов апстримов
  (`HUB_SECRET_KEY`) есть только у `mcp-hub` и `dashboard`; у `vera3-mcp` его нет.
- Цена — отдельный `location = /hub/mcp` в nginx (тот же файл
  `infra/nginx/vera3-mcp.location.conf`, ручной `nginx -t && systemctl reload nginx`)
  и строка в матрице сборки и покрытия CI.

Комната и память Веры подключены к хабу как обычные апстримы по внутреннему
адресу `http://mcp:8000/mcp` — тот же код, те же права, что у прямого входа.

## Протокол

- `POST /hub/mcp`, заголовок `Authorization: Bearer <токен агента>`.
- Методы: `initialize` (версии `2025-11-25`, `2025-06-18`, `2025-03-26`;
  неизвестная — ответ `2025-06-18`), `ping`, `tools/list`, `tools/call`;
  уведомления — `202`. Остальное — `-32601`. Пакеты JSON-RPC (массив) не
  поддерживаются (`-32600`), тело больше 1 МБ — `413`.
- `GET`/`DELETE` — `405`: потока SSE и сессий у хаба нет, каждый запрос самостоятелен.
- Запрос с заголовком `Origin` — `403`: агенты не браузеры, это защита от
  DNS-rebinding и CSRF.
- Имена инструментов: `<проект>__<апстрим>__<инструмент>`
  (`tool_name` / `split_tool_name`, `vera_shared/hub/names.py`). Слаги проекта
  и апстрима — `[a-z][a-z0-9]{1,15}`, без `_`, пара уникальна в БД — коллизий
  нет. К описанию добавляется метка `[Проект / апстрим]`. Имя длиннее 128
  символов (лимит MCP) пропускается с предупреждением в лог.
- Инструмент вне прав агента, несуществующий и «ждущий секрета» дают одну и ту
  же ошибку `-32602 unknown tool`: агент не узнаёт, что стоит за хабом.
- Ошибка JSON-RPC апстрима передаётся агенту с его кодом и префиксом
  `проект/апстрим:`; таймаут, занятость и недоступность — `-32001`.

## Проекты

`PROJECTS`: `vera` (Vera), `aib` (AIbroker), `sniffer` (SnifferBot), `sim`
(SIM), `stepan` (Stepan2), `itstep` (IT STEP / SintOS), `personal` (Personal).
Список зашит в коде, а не в БД: проект — граница прав, а не настройка.

## Агенты и права

- Таблица `hub_agents`: имя, sha256 токена (`token_hash`), первые 9 символов
  токена для опознания (`token_prefix`), список прав `allow`, `enabled`.
- Токен (`vhub_…`, `new_agent_token`) выдаётся владельцем в админке
  (`create_agent`, `rotate_agent`) и показывается **один раз**; в БД — только хеш.
- Права (`normalize_allow`, `allowed`): `*` (`ALL`) — все коннекторы, включая
  будущие (так по ТЗ владельца #12805 заведены Duet и DOT, T1 §18.2 п.2);
  `проект` — все апстримы проекта, `проект/апстрим` — один. `*` поглощает
  остальные записи. Чтение и запись хаб не разделяет: что умеет коннектор, то
  агенту и доступно.
- `tools_mode` (миграция 102): `full` — `tools/list` отдаёт все инструменты (как
  раньше, для Claude Code и Codex со своим поиском); `catalog` — три инструмента
  каталога для серверных агентов (ленивая загрузка, T1 §18.2 п.4).
- Права Duet и DOT (миграция `103_hub_full_agents.sql`, решение владельца #13026:
  «2 да полные»): записям `claude-duet` и `dot` явно ставится `allow = ["*"]` — все
  коннекторы хаба, сегодняшние и будущие. Других записей миграция не касается.
  Если запись с таким именем уже была, её прежний токен хаба заменяется случайным,
  никому не выданным: старый `vhub_…` не получает `*` (права токена не расширяются),
  `enabled` и `tools_mode` не меняются — выключенный владельцем агент остаётся
  выключенным. Прежнее состояние записей сохраняется в `hub_agents_pre103`; откат
  (строка `Rollback:` в файле) возвращает его в точности и удаляет только созданное
  миграцией (`test_hub_agents_migration_pg.py`).
- Вход Duet и DOT по OAuth Веры (`vera_shared/hub/oauth.py`, отдельно от миграции 103):
  Duet и DOT — клиенты claude.ai и ChatGPT, у которых только OAuth. OAuth-сервер
  `vera3-mcp` выпускает грант мира `hub` (ресурс `HUB_RESOURCE` =
  `https://dima.veranda.my/hub/mcp`, область `hub:use`, discovery
  `HUB_METADATA_PATH`); кому можно — `hub_actors()` (`HUB_OAUTH_ACTORS`, по умолчанию
  `claude-duet,dot`), владелец подтверждает на обычной странице согласия. Хаб
  (`agent_for_bearer`) принимает токен `vhub_…` как раньше, а иначе ищет живой
  грант в `room_oauth_grants` по sha256 (`agent_by_grant`): ресурс хаба, область
  `hub:use`, субъект из `hub_actors()`, включённый агент хаба с тем же именем. 401 хаба
  несёт `hub_challenge()` — клиент сам находит OAuth-сервер. Гранты комнаты, памяти и
  Telegram хаб не принимает; грант хаба не открывает ни комнату, ни память напрямую.
  OAuth-грант не кэшируется (`cacheable`): грант, `enabled` и `allow` читаются из БД на
  каждом запросе, так что отзыв гранта, отключение агента и снятие права действуют со
  следующего вызова, и на уже открытом соединении. Кэш 30 с остаётся только у `vhub_…`.
- Объём `*` для Duet и DOT: все коннекторы хаба, сейчас и будущие (память Веры с
  записью, комната и Офис, Сниффер, видео Брокера, IT STEP после секрета, затем
  Telegram, Брокер, Финансы, SIM), все их инструменты — и чтение, и запись. Платные
  и внешние действия подтверждаются так же, как у самого коннектора (например
  `confirm_paid_generation` у видео Брокера); новых проверок хаб не добавляет.
- Вход (`AgentAuth.resolve`): поиск по хешу (`agent_by_token`), кэш 30 с на
  найденного и на неверный токен; кэши раздельные, поток мусорных токенов не
  вытесняет настоящих агентов (`CACHE_LIMIT`). Отключение агента или ротация токена
  действуют не позже чем через 30 с. `last_seen_at` обновляется не чаще раза в
  5 минут (`touch_agent`).
- Частоту и параллелизм режет nginx теми же зонами, что `/mcp`: ключ —
  заголовок `Authorization`, то есть токен агента.

## Апстримы

Таблица `hub_upstreams` (модель `HubUpstreamRow`, миграция `064_mcp_hub.sql`):
`project`, `slug`, `title`, `transport` (`http` | `stdio`), `url` или
`command`, `auth_kind`, `auth_header`, `secret_enc`, `enabled`, `hint`
(подсказка в админке), `timeout_s` (1–120), `max_concurrency` (1–16) и поля
здоровья. Проверка настроек до записи — `UpstreamSpec.validate`
(`vera_shared/hub/spec.py`).

Авторизация апстрима (`auth_kind`):

| Транспорт | Вид | Что делает с секретом |
|---|---|---|
| http | `none` | без секрета |
| http | `bearer` | `Authorization: Bearer <секрет>` |
| http | `header` | свой заголовок `auth_header: <секрет>` (служебные заголовки протокола запрещены) |
| http | `url` | секрет — полный URL с токеном (для серверов, где токен в адресе); поле `url` — только справочное, без токена |
| stdio | `none` / `env` | `env`: секрет кладётся в переменную окружения `auth_header` дочернего процесса |

Клиенты (`vera_hub/upstream_http.py`, `vera_hub/upstream_stdio.py`):

- `HttpUpstream` — Streamable HTTP: `initialize` лениво, сессия
  `Mcp-Session-Id` переживает вызовы, `404` на сессию — один повтор с новым
  `initialize`. Ответ — JSON или SSE (берётся сообщение с нашим id). Тело
  ответа ограничено 8 МБ. Редиректы **не** выполняются: ответ 3xx — ошибка
  `down` с просьбой указать конечный URL (у Sniffer — сразу `/mcp/catalog`). На
  чужой хост httpx снял бы только `Authorization`, а свой заголовок с секретом и
  тело вызова ушли бы по адресу, который назвал апстрим (утечка и SSRF).
  Встречные запросы сервера (`ping` с тем же id) ответом не считаются (`is_reply`).
- Логгеры `httpx`/`httpcore` подняты до WARNING: на INFO httpx печатает полный
  URL запроса, а у `auth_kind=url` секрет и есть URL.
- `StdioUpstream` — дочерний процесс, JSON-RPC построчно, перезапуск, если
  умер. Окружение — только `PATH`/`HOME`/`LANG`/`LC_ALL`/`TZ` плюс секрет:
  `HUB_SECRET_KEY` и `DATABASE_URL` хаба процессу не достаются. stderr
  отбрасывается (stdio-серверы печатают туда токены и тела). Запись в уже
  закрытый stdin — перезапуск и один повтор (запрос до процесса не дошёл);
  смерть процесса посреди вызова — ошибка без повтора (вызов мог исполниться).
  Строка длиннее 8 МБ или гибель читателя — процесс убивается и поднимается
  заново при следующем вызове; `ping` сервера получает ответ.

Лимиты (`Registry.call`, `vera_hub/upstreams.py`): семафор на апстрим —
не больше `max_concurrency` параллельных вызовов, ожидание очереди 2 с, потом
ответ `busy`; таймаут `timeout_s` на вызов — `timeout`. Общий пул соединений
ждёт свободное место не больше 3 с (`busy`), а клиент апстрима после правки
настроек пересобирается под замком — без лишних stdio-процессов. Один зависший апстрим
отвечает агенту ошибкой и не держит остальные. Настройки апстримов читаются из
БД с кэшем 15 с: правка в админке действует без перезапуска.

`Upstream.blocker()` — почему апстрим сейчас не вызывается: `disabled`,
`needs_secret` (секрет нужен, но не задан), `needs_config` (нет URL/команды).
Такие апстримы не попадают в `tools/list`.

### Категории и каталог коннекторов

Категории — в базе, а не в коде: таблица `hub_categories` (`HubCategoryRow`:
`id`, `title`, `sort`; миграция `102_hub_categories.sql`; `list_categories`,
`save_category` в `vera_shared/hub/repo_categories.py`). Новая категория
добавляется из пульта (`POST /console/api/hub/categories`) без выката. Стартовые:
Память, Переписка, Деньги, Агенты, Проекты, Личное.

Поля коннектора в `hub_upstreams` (миграция 102, проверка в `UpstreamSpec.validate`):
`category_id` (категория; без неё — «Без категории»), `summary` (одна строка «что
умеет», до 200 символов), `direct_for` (темы, для которых это прямой источник, до 20),
`cache_ttl_s` (срок кеша ответов на чтение, 0–3600, по умолчанию 60; использует H2),
`last_ok_at` и `latency_ms` (время последнего успеха и длительность последней
проверки, пишет `set_health`). Имена инструментов `проект__апстрим__инструмент` не
меняются: категория — группировка в каталоге, а не часть имени.

### Статус для пульта

`hub_status()` (`vera_shared/hub/status.py`, `build_status`, `connector_state`,
`connector_view`) — единственный источник числа «коннекторы N из M». Его отдают
`GET /hub/status` хаба (`STATUS_PATH`, только внутри сети стека — nginx наружу
пускает один `/hub/mcp`) и `GET /console/api/hub/status` пульта
(`dashboard/console/hub_api.py`, вход владельца). Ответ:

```
{"total":11,"ok":4,"categories":[{"id":"memory","title":"Память","connectors":[
  {"id":"vera/memory","title":"…","project":"Vera","summary":"…","direct_for":[],
   "state":"ok|down|off|no_secret","last_ok_at":"…Z","checked_at":"…Z",
   "latency_ms":40,"tools":25,"error":""}]}]}
```

`state`: `off` — выключен или нет адреса/команды; `no_secret` — нужен секрет;
`ok` — последняя проверка прошла; `down` — не прошла или ещё не было
(`NOT_CHECKED`). Поле `error` — только вид ошибки и код HTTP (`public_error`): сырой
`health_error` может нести текст ответа апстрима, а у `auth_kind=url` секрет — сам адрес,
поэтому наружу он не отдаётся; в ответе нет и `url`. Текст rpc-ошибки апстрима
`health_loop` и в базу не пишет (`stored_error`). Коннектор без категории или с
удалённой попадает в категорию `other`: в настоящую, если владелец её завёл, иначе
в резервную «Без категории» — без дубля.

Кто видит: `/console/api/hub/status` и `POST /console/api/hub/categories` — под
`require_console` (сессия пульта выдаётся только после входа владельца, `is_owner_session`
в `auth_routes`); запись — ещё и `require_same_origin`. `GET /hub/status` хаба наружу не
проксируется: порт `127.0.0.1:8008`, nginx отдаёт только `location = /hub/mcp`. M = `total` (все коннекторы), N = `ok`. Тема живых обновлений
`hub` (`pg_notify` из триггеров миграции 102 при смене видимого состояния).

### Каталог и здоровье

- `Catalog` кэширует `tools/list` каждого апстрима на 5 минут (с пагинацией
  `nextCursor`, до 10 страниц). `tools/list` агента дозапрашивает только
  устаревшие апстримы — параллельно, с таймаутом не больше 10 с; не ответивший
  апстрим отдаёт прежний список или выпадает, остальные отдаются.
- `health_loop` раз в `HUB_HEALTH_INTERVAL_S` (60 с, не меньше 15) делает
  `check_all`: `initialize` + `tools/list` на каждый апстрим, итог —
  `set_health` в `hub_upstreams` (`ok` / `down` с видом ошибки / `needs_secret` /
  `needs_config` / `disabled`, число инструментов, `latency_ms`; при `ok` —
  `last_ok_at`). Это и есть статус в админке и в `/hub/status`.

## Секреты

- Секрет апстрима хранится только в `hub_upstreams.secret_enc` как шифротекст
  Fernet (`seal`/`unseal`, `vera_shared/hub/secrets.py`, формат `enc1:` из
  `vera_shared.crypto`). CHECK в миграции не пускает в колонку открытый текст.
- Ключ — `HUB_SECRET_KEY` (≥32 символов, `openssl rand -hex 32`, `hub_key`),
  отдельный от общего `TOKEN_SECRET`: его получают только `mcp-hub` и
  `dashboard`. `mcp-hub` без ключа не стартует (`HubKeyMissing`).
- Админка: поле секрета — только на запись (`type=password`, пустое значение
  оставляет прежний секрет, отдельная галка — стереть). После сохранения
  страница показывает лишь «задан / нет» (`upstream_dict` отдаёт `has_secret`,
  без шифротекста). Страницы `/hub` — `Cache-Control: no-store`.
- Серверный CLI (`vera_hub.cli`, `set_secret`) читает секрет из stdin, не из
  аргументов (argv видно в `ps` и в истории shell):
  `printf %s "$TOKEN" | docker exec -i vera3-mcp-hub python -m vera_hub.cli secret vera/room`.
- Агент секрета не видит: он не уходит ни в ответ `tools/list`/`tools/call`,
  ни в журнал, ни в логи; `repr` апстрима его не печатает.
- **Агенты секреты не вводят.** Токены чужих сервисов (IT STEP, Google,
  Atlassian, личный Telegram) заносит Дима в админке. Сервисные токены наших
  собственных сервисов заводятся на сервере штатным способом этих сервисов и
  кладутся CLI прямо из серверного окружения — не копируются с ноутбука.

## Журнал вызовов

`hub_calls` (`HubCallRow`, `record_call` → `insert_call` фоновой задачей,
`drain_calls` при остановке): агент, метод, имя инструмента, проект, апстрим,
статус (`ok`, `tool_error` — `isError` в результате, `error`, `timeout`,
`busy`, `denied`), длительность в мс, вид ошибки. **Без аргументов, ответов и
заголовков** — персональные данные и секреты туда не попадают. Последние 100
вызовов — в админке (`recent_calls`).

## Агент за хабом в комнате и памяти Веры

Хаб ходит в `/mcp` одним сервисным токеном `hub` (запись в `ROOM_TOKENS` и в
`MCP_TOKENS`) и передаёт имя своего агента заголовком `X-Vera-Hub-Agent` —
только внутренним апстримам (`HUB_INTERNAL_HOSTS`, по умолчанию `mcp`,
`internal_hosts`); внешним сервисам имя агента не уходит. `vera3-mcp`
учитывает заголовок только у клиентов из `HUB_DELEGATE_CLIENTS` (по умолчанию
`hub`; `hub_clients`, `delegated_client` в `vera_mcp/hub_delegate.py`): агент
`dot` за хабом пишет в комнату как `hub/dot`, в `mcp_audit.client` — тоже
`hub/dot`. Префикс `hub/` не даёт выдать себя за настоящего агента комнаты:
`ROOM_ATTEST_ACTORS` и `ROOM_OAUTH_ACTORS` его не содержат. Адресовать такому
агенту сообщение в комнате — `to_agent="hub/dot"`.

## Админка `/hub`

Только владелец (`owner_or_redirect` на GET, `owner_post_gate` — владелец и
запрос со страницы дашборда — на POST). Пункт «MCP-хаб» в меню.

- Проекты и апстримы: статус здоровья, число инструментов, время проверки,
  подсказка; форма правки и форма добавления (`upstream_form`, `hub_save_upstream`).
- Агенты: токен (только префикс), права галками по проектам и апстримам,
  вкл/выкл, «выпустить новый токен» (`agent_form`, `hub_save_agent`,
  `hub_rotate_agent`). Новый токен показывается одной страницей (`token_page`).
- Журнал вызовов (`calls_section`).

## Что подключено (2026-11-27)

| Проект | Апстрим | Статус | Как подключён |
|---|---|---|---|
| Vera | `vera/room` | подключён | `http://mcp:8000/mcp`, сервисный токен `hub` в `ROOM_TOKENS` |
| Vera | `vera/memory` | подключён | `http://mcp:8000/mcp`, сервисный токен `hub` в `MCP_TOKENS`; полный доступ к памяти — агентам только по решению Димы |
| AIbroker | `aib/video` | подключён | `https://aib.zapleo.com/mcp/video`, ключ приватного video-only проекта Broker `vera-hub-video` (скоуп `llm:video`, потолки трат); генерация платная, инструмент сам требует `confirm_paid_generation` |
| AIbroker | `aib/broker` | не заведён: ждёт скоупов и секрета | stdio `python -m vera_hub.broker_mcp`, секрет — ключ хаба в Брокере (`auth_kind=env`, `auth_header=BROKER_MANAGEMENT_KEY`); см. «Коннектор Брокера» ниже |
| SnifferBot | `sniffer/catalog` | подключён | `https://lbot.zapleo.com/mcp/catalog`, публичный, без ключа |
| SnifferBot | `sniffer/personal` | подключён | `https://lbot.zapleo.com/mcp/personal`, личный ключ Димы, выпущен на сервере Sniffer тем же `CatalogWatchRepository.issue`, что команда `/mcp` бота |
| IT STEP | `itstep/crm` | ждёт секрета | токен в URL выдаёт IT STEP, заносит Дима |
| IT STEP | `itstep/sintos` | ждёт секрета | bearer-токен выдаёт IT STEP, заносит Дима |
| IT STEP | `itstep/atlassian` | выключен | решение Димы: свой API-токен или OAuth-клиент Atlassian |
| Personal | `personal/google` | выключен | решение Димы: собственный OAuth-клиент Google на сервере |
| Personal | `personal/telegram` | выключен | решение Димы: перенос личной MTProto-сессии на сервер |
| Stepan2 | `stepan/stepan` | выключен | stdio-сервер `stepan_mcp.py` живёт на ноутбуке; для хаба — поднять HTTP-сервисом в стеке stepan2 |
| SIM | — | — | своего MCP нет; видео — через `aib/video` |

MCP на DOT-ПК (ChatGPT/Codex, Office, собственные инструменты Dot) —
запрос Dot в комнате Vera, сообщение #7767; подключаются в хаб после его ответа.

### Коннектор Брокера `aib/broker` (H1 + Брокер, T1 §18.2)

Тонкий MCP поверх AIbroker `/management/*`: здоровье провайдеров, очереди, расход. Своего
MCP у этих ручек нет, поэтому коннектор — stdio-процесс в образе хаба
(`vera_hub/broker_mcp.py`, `BrokerConnector`; инструменты — `broker_tools.py`, `Tool`,
`READ_TOOLS`, `WRITE_TOOLS`, `ToolInputError`; белые списки ответа — `broker_shapes.py`,
`SHAPES`, `shape`). Адрес Брокера зашит (`https://aib.zapleo.com`), редиректы не идут.

| Инструмент (`aib__broker__…`) | Ручка Брокера | Скоуп ключа |
|---|---|---|
| `health` | `GET /management/health` | `queues:read` |
| `queues`, `queue`, `queue_stats` | `GET /management/queues`, `/queues/{name}`, `/queues/{name}/stats` | `queues:read` |
| `usage` | `GET /management/usage?from=&to=` | `usage:read` |
| `queue_activate`, `queue_rollback` (запись) | `POST …/versions/{v}/activate`, `POST …/rollback` | `queues:write` |

- **Ключ — отдельный, не ключ пульта.** У ключа пульта (`BROKER_MANAGEMENT_KEY` dashboard)
  есть `projects:read` и `limits:write`; хабу они не нужны. В AIbroker для хаба отдельная пара
  `HUB_MANAGEMENT_KEY_SHA256` / `HUB_MANAGEMENT_SCOPES` (AIbroker PR #273): ей можно выдать
  только `usage:read`, `queues:read`, `queues:write`, а коннектору хватает двух первых.
  `projects:read` или `limits:write` на этом ключе Брокер не принимает (503).
- **Запись выключена по умолчанию.** `queue_activate` и `queue_rollback` не попадают в
  `tools/list` и не вызываются, пока в команде апстрима нет `--allow-writes` (`WRITES_FLAG`).
  Команду меняет только владелец в админке хаба. Вторая граница — скоуп `queues:write`, который
  не выдаётся. Откат требует явного `to`: повтор не откатывает дальше. Повторное включение
  той же версии Брокер не меняет.
- **Ни ключа, ни текста провайдера наружу.** Ответ Брокера проходит через `shape`: только
  поля из `SHAPES` нужного типа, строки до 200 символов, списки до 200 элементов. Тело
  ошибки Брокера агенту не уходит — только свой текст по коду (`401/403/404/409/422/503`);
  у 422 — список нарушенных правил очереди. `repr` коннектора ключ не печатает.
- **Права по агенту — обычные права хаба.** Duet и DOT (`*`) видят коннектор сразу; любой
  другой агент — только с `aib` или `aib/broker` в `allow`. Новых проверок нет.
- **До B2.** Ручки очередей и `/management/health` приходят с AIbroker #272 (B2). До его выката
  эти инструменты честно отвечают «нет такой ручки» (404); `usage` работает сразу после
  выдачи `usage:read`.

Включение (по порядку, после слияния AIbroker #273 и выдачи скоупов): владелец (или назначенный
им) выпускает 64-hex ключ на сервере Брокера, кладёт его SHA-256 в `HUB_MANAGEMENT_KEY_SHA256`,
ставит `HUB_MANAGEMENT_SCOPES=usage:read,queues:read` и пересоздаёт контейнер API; в админке хаба
заводит апстрим `aib/broker` (stdio, команда `python -m vera_hub.broker_mcp`, `auth_kind=env`,
`auth_header=BROKER_MANAGEMENT_KEY`, категория «Агенты») и кладёт сам ключ секретом через CLI
(`printf %s "$KEY" | docker exec -i vera3-mcp-hub python -m vera_hub.cli secret aib/broker`).
Отключение — выключить апстрим в админке или снять переменные в Брокере.

### HeyGen в хаб не подключается

Технически можно: у `https://mcp.heygen.com/mcp/v1/` есть динамическая
регистрация OAuth-клиента, refresh_token и device_code. Но по правилам HeyGen
MCP-вход разрешён только AI-приложениям для собственного аккаунта
пользователя; шлюзы и посредники, через которые ходят другие агенты,
запрещены. Генерация через хаб поставила бы под риск аккаунт. HeyGen MCP
остаётся подключённым напрямую к Claude; для генерации из наших сервисов —
разрешённый путь, REST API HeyGen через Broker (`aib/video` с провайдером
`heygen`, если владелец выдаст проекту скоуп `llm:video:heygen`).

### Только локально, в хаб не переносятся

claude-in-chrome, computer-use, встроенный браузер, terminal,
scheduled-tasks, mcp-registry, служебные `ccd_*`, Codex `node_repl` —
привязаны к ноутбуку или приложению. Коннекторы claude.ai на OAuth аккаунта
(Gmail, Drive, Calendar, Atlassian) в хаб не переносятся: для сервера нужен
собственный клиент.

## Подключить агента

```bash
claude mcp add --transport http vera-hub https://dima.veranda.my/hub/mcp \
  --header "Authorization: Bearer <токен агента из админки>"
```

Codex CLI (`~/.codex/config.toml`):

```toml
[mcp_servers.vera-hub]
url = "https://dima.veranda.my/hub/mcp"
bearer_token_env_var = "VERA_HUB_TOKEN"
```

## Эксплуатация

- Env (`infra/.env`): `HUB_SECRET_KEY`; сервисный токен `hub` — в
  `ROOM_TOKENS` и `MCP_TOKENS` (разные значения, правило `validate_room_tokens`).
- Миграция `064_mcp_hub.sql` — до выкладки (`scripts/apply_migration.sh`).
- nginx: `location = /hub/mcp` в `infra/nginx/vera3-mcp.location.conf`, после
  выкладки один раз `nginx -t && systemctl reload nginx`.
- CLI в контейнере: `secret <проект/апстрим>` (секрет из stdin),
  `agent-create <имя> [права…]` (печатает токен один раз),
  `agent-set <имя> [--allow …] [--disable|--enable]` (`set_agent`).
- Монитор подхватывает контейнер сам (список берётся из `compose config`),
  `/healthz` открыт.

## Код

| Где | Что |
|---|---|
| `shared/vera_shared/db/models_hub.py` | `HubUpstreamRow`, `HubCategoryRow`, `HubAgentRow`, `HubCallRow`, `upstream_dict` |
| `shared/vera_shared/hub/repo_categories.py` | `list_categories`, `save_category` |
| `shared/vera_shared/hub/oauth.py` | `HUB`, `HUB_RESOURCE`, `HUB_SCOPES`, `HUB_METADATA_PATH`, `hub_actors`, `hub_challenge`, `agent_by_grant` |
| `shared/vera_shared/hub/status.py` | `hub_status`, `build_status`, `connector_state`, `connector_view`, `public_error` |
| `services/dashboard/src/dashboard/console/hub_api.py` | `status` — `GET /console/api/hub/status`; `put_category` (тело `Category`) — `POST /console/api/hub/categories` |
| `shared/vera_shared/hub/names.py` | `PROJECTS`, `ALL`, `HubNameError`, `valid_slug`, `valid_category`, `valid_agent_name`, `tool_name`, `split_tool_name`, `normalize_allow`, `allowed` |
| `shared/vera_shared/hub/secrets.py` | `hub_key`, `HubKeyMissing`, `seal`, `unseal`, `new_agent_token`, `token_hash` |
| `shared/vera_shared/hub/spec.py` | `UpstreamSpec` (`validate`), `needs_secret` |
| `shared/vera_shared/hub/repo_upstreams.py` | `list_upstreams`, `save_upstream`, `set_health` |
| `shared/vera_shared/hub/repo_agents.py` | `list_agents`, `create_agent`, `update_agent`, `rotate_agent`, `agent_by_token`, `touch_agent`, `insert_call`, `recent_calls` |
| `services/mcp-hub/src/vera_hub/app.py` | `build_app`: `/hub/mcp`, `/healthz`, `/hub/status`, lifespan с `health_loop` |
| `services/mcp-hub/src/vera_hub/rpc.py` | `HubRpc` (`handle`), `error` — JSON-RPC-ответ с ошибкой |
| `services/mcp-hub/src/vera_hub/auth.py` | `AgentAuth` (`resolve`), `AgentCtx` (`tools_mode`), `agent_for_bearer`, `cacheable` |
| `services/mcp-hub/src/vera_hub/upstreams.py` | `Registry` (`upstreams`, `find`, `call`, `close`), `Upstream` (`of`, `blocker`), `Client`, `internal_hosts` |
| `services/mcp-hub/src/vera_hub/upstream_http.py` | `HttpUpstream` (`request`) |
| `services/mcp-hub/src/vera_hub/upstream_stdio.py` | `StdioUpstream` (`request`) |
| `services/mcp-hub/src/vera_hub/catalog.py` | `Catalog` (`refresh`, `cached`, `tools_for`) |
| `services/mcp-hub/src/vera_hub/health.py` | `health_loop`, `check_all`, `interval_s`, `stored_error` |
| `services/mcp-hub/src/vera_hub/calls.py` | `record_call`, `drain_calls` |
| `services/mcp-hub/src/vera_hub/errors.py` | `UpstreamError` (`kind`: timeout, busy, down, protocol, rpc) |
| `services/mcp-hub/src/vera_hub/broker_mcp.py` | `BrokerConnector` (`call`, `handle`), `serve`, `main` — коннектор `aib/broker` |
| `services/mcp-hub/src/vera_hub/broker_tools.py` | `Tool` (`request`, `view`), `READ_TOOLS`, `WRITE_TOOLS`, `ToolInputError` |
| `services/mcp-hub/src/vera_hub/broker_shapes.py` | `SHAPES`, `shape` |
| `services/mcp-hub/src/vera_hub/cli.py` | `set_secret`, `set_agent` |
| `services/dashboard/src/dashboard/hub_routes.py` | `hub_page`, `hub_save_upstream`, `hub_save_agent`, `hub_rotate_agent` |
| `services/dashboard/src/dashboard/hub_forms.py` | `form_id`, `upstream_from_form`, `secret_from_form`, `grants_from_form` |
| `services/dashboard/src/dashboard/hub_view.py` | `hub_intro`, `health_pill`, `upstream_form`, `upstreams_section` |
| `services/dashboard/src/dashboard/hub_view_agents.py` | `agent_form`, `agents_section`, `calls_section`, `token_page` |
| `services/mcp/src/vera_mcp/hub_delegate.py` | `hub_clients`, `delegated_client` |

Тесты: `tests/unit/test_hub_protocol.py` (протокол, права, изоляция секретов),
`test_hub_upstreams.py` (таймаут и лимит апстрима, сессии, SSE, stdio,
здоровье), `test_hub_store.py` (имена, проверка настроек, шифрование,
репозитории, CLI), `test_hub_catalog_status.py` (категории, поля каталога,
`/hub/status` и тема `hub`), `test_hub_star.py` (право `*` видит все коннекторы),
`test_hub_oauth.py` (вход Duet и DOT по OAuth-гранту),
`test_hub_admin.py` (админка, атрибуция `hub/<агент>`), `test_hub_hardening.py`
(редиректы, логи, stdio-читатель, встречные запросы — находки ревью),
`test_hub_broker.py` (коннектор Брокера: скоупы, утечки, запись по флагу, права через хаб, stdio).
