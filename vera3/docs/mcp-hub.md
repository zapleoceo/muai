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
  Telegram хаб не принимает (к Telegram у хаба свой внутренний путь, раздел ниже); грант хаба не открывает ни комнату, ни память напрямую.
  OAuth-грант не кэшируется (`cacheable`): грант, `enabled` и `allow` читаются из БД на
  каждом запросе, так что отзыв гранта, отключение агента и снятие права действуют со
  следующего вызова, и на уже открытом соединении. Кэш 30 с остаётся только у `vhub_…`.
- `sniffer/owner` в `*` не входит (`EXACT_GRANT_UPSTREAMS`) и выдаётся отдельной строкой. С 22.12.2026 по решению
  владельца она есть у обоих: `claude-duet` и `dot` имеют `allow = ["*", "sniffer/owner"]`.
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

### Режим каталога и кеш ответов (H2)

Часть H2 «Логика агентов» (T1 §18.3). Оба переключателя по умолчанию выключены и
меняют поведение только своих агентов.

- **Режим каталога** — `HUB_CATALOG_MODE=on` (`catalog_mode_on`, `vera_hub/lazy.py`).
  Агент с `tools_mode = catalog` получает в `tools/list` три инструмента
  (`META_TOOLS`): `hub_catalog` — коннекторы по категориям, `hub_tools(connector)` —
  описания инструментов одного коннектора, `hub_call(name, arguments, purpose?)` —
  вызов по полному имени. Флаг выключен — такой агент видит полный список, как
  раньше; агенты `full` (Claude Code, Codex, Duet, DOT) не меняются и `hub_*` не
  вызывают. Ответ `hub_catalog` (`catalog_view`) содержит только разрешённые агенту
  и пригодные к вызову коннекторы (`ok`/`down`), без адресов, секретов, задержек и
  времени проверки — он входит в неизменную часть промпта и побайтно стабилен. Поля
  коннектора: `id`, `summary`, `direct_for`, `state`, `tools`, `helps_with`. При 20
  коннекторах ответ укладывается в 1500 токенов (приёмка H1 п.2). Обработчики —
  `MetaTools` (`vera_hub/meta.py`, `fresh`, `hub_catalog`, `hub_tools`;
  `tool_result` упаковывает ответ; подсказки `helps_with` — `helps_for`, см. ниже). Права и `enabled` агента режим каталога читает из БД на каждом вызове
  (`agent_rights` в `repo_agents.py`): снятое право, выключение агента или перевод в
  `full` действуют со следующего вызова, без 30 с кэша входа. Так же и обычный
  `tools/call` по полному имени от такого агента (`_direct`): права свежие на обоих путях. Если права из БД
  прочитать не удалось, режим каталога отказывает («hub catalog is unavailable»), а не
  отвечает по старым правам. Чужой и несуществующий коннектор дают одну ошибку.
- **Кеш ответов на чтение** — `HUB_RESPONSE_CACHE=on` (`response_cache_on`,
  `ResponseCache` в `vera_hub/response_cache.py`). Работает только для `hub_call`.
  Кешируется успешный ответ инструмента с явной отметкой `annotations.readOnlyHint
  = true` (`read_only`; без отметки вызов считается записью) у коннектора с
  `cache_ttl_s > 0` на `cache_ttl_s` секунд. Ответы личных и своих коннекторов Веры не
  кешируются никогда (`PRIVATE_PROJECTS`: проекты `vera` и `personal` — память, комната,
  Telegram, Google, финансы; а также любой адрес из `HUB_INTERNAL_HOSTS`): они зависят от
  агента и от скрытого владельцем, а кеш хаба скрытие не видит. Ключ (`cache_key`): агент, коннектор,
  версия настроек коннектора (`updated_at`), инструмент, аргументы — ответ одному
  агенту другому не отдаётся (внутренние коннекторы отвечают по имени агента), а
  правка коннектора в пульте сама обнуляет его записи. Любой вызов не-чтения
  через хаб (и `hub_call`, и обычный `tools/call` любого агента) сбрасывает кеш
  коннектора у всех агентов; чтение, начатое до записи, в кеш уже не кладётся
  (номер поколения коннектора). Права проверяются до кеша. Ответ `hub_call` несёт
  `_meta["vera.hub"] = {"cache": "hit"|"miss", "ms": …}`, попадание пишется в
  `hub_calls` со статусом `cache_hit` (приёмка H2 п.3). Предел — 512 записей и
  256 КБ на ответ; ошибки не кешируются. Кеш только в памяти процесса хаба: в БД,
  логи и журнал ответы не попадают. Описание инструмента берётся из каталога
  (`Catalog.tool_spec`, `Catalog.ensure`, `prefixed`).
- **Подсказки источников** — `HUB_SOURCE_STATS=on` (миграция `104_hub_source_stats.sql`;
  до её применения флаг не включать). `purpose` из `hub_call` (через `clean_purpose`:
  одна строка, до 64 символов) уходит фоновой задачей `record_source` → `note_call` →
  `record_source_call` в `hub_source_stats` (`HubSourceStatRow`): вызовы и средняя
  длительность на агента, цель и коннектор. Отметки «пригодился» агент сдаёт после
  прогона (`report_sources`, [agent-runtime.md](agent-runtime.md)). В `hub_catalog`
  поле `helps_with` (`helps_for` → `helps_with`) — до трёх целей, для которых
  коннектор чаще всего пригождался **этому** агенту; чужая статистика в каталог не
  попадает. Это подсказка, не ограничение. Без флага, без таблицы или при ошибке
  БД `helps_with` пуст, а вызов агента проходит как обычно.

### Статус для пульта

`hub_status()` (`vera_shared/hub/status.py`, `build_status`, `connector_state`,
`connector_view`) — единственный источник числа «коннекторы N из M». Его отдают
`GET /hub/status` хаба (`STATUS_PATH`, только внутри сети стека — nginx наружу
пускает один `/hub/mcp`) и `GET /console/api/hub/status` пульта
(`dashboard/console/hub_api.py`, вход владельца). Ответ:

```
{"total":11,"connected":4,"ok":4,"down":0,"pending":0,"not_connected":7,
 "categories":[{"id":"memory","title":"Память","connectors":[
  {"id":"vera/memory","title":"…","project":"Vera","summary":"…","direct_for":[],
   "enabled":true,"state":"ok","last_ok_at":"…Z","checked_at":"…Z",
   "latency_ms":40,"tools":25,"error":""}]}]}
```

`off` означает выключенный или неполностью настроенный коннектор. `no_secret` означает,
что не задан ключ. `ok` и `down` отражают успешную и неуспешную проверки, `pending`
в проекции `connector_view` означает ожидание проверки после настройки. Каталог инструментов
использует операционное `connector_state`. Поле `error` содержит только вид ошибки и код HTTP (`public_error`). Сырой
`health_error` может нести текст ответа апстрима, а у `auth_kind=url` секрет — сам адрес,
поэтому наружу он не отдаётся; в ответе нет и `url`. Текст rpc-ошибки апстрима
`health_loop` и в базу не пишет (`stored_error`). Коннектор без категории или с
удалённой попадает в категорию `other`: в настоящую, если владелец её завёл, иначе
в резервную «Без категории» — без дубля.

Кто видит: `/console/api/hub/status` и `POST /console/api/hub/categories` — под
`require_console` (сессия пульта выдаётся только после входа владельца, `is_owner_session`
в `auth_routes`); запись — ещё и `require_same_origin`. `GET /hub/status` хаба наружу не
проксируется: порт `127.0.0.1:8008`, nginx отдаёт только `location = /hub/mcp`. Плитка показывает `ok` из `connected`, то есть настроенных и включённых подключений. Предупреждение учитывает только `down`. Тема живых обновлений
`hub` (`pg_notify` из триггеров миграции 102 при смене видимого состояния).

В личном хабе пульта `visible_in_personal_hub` убирает из витрины `stepan/stepan`
и `itstep/crm`. Оба подключения остаются в реестре и в списках доступа агентов.
Экраны показывают переключатель владельца и результат последней проверки отдельно.
`vera_hub_upstream_enabled` (`UpstreamSwitch`) меняет флаг через `set_upstream_enabled`,
сохраняет адрес и секрет и ждёт очередной проверки доступности.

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

## Telegram в хабе

Личная MTProto-сессия уже на сервере (`vera3-ingestor-telegram`), поэтому апстрим
`personal/telegram` — обычный HTTP: `http://mcp:8000/mcp/telegram-hub` (внутренний хост
`mcp`, значит заголовок `X-Vera-Hub-Agent` уходит), bearer — сервисный токен `hub`.
Снаружи путь закрыт в nginx (`location = /mcp/telegram-hub` → 404).

- Вход (`BearerAuthMiddleware._telegram_hub`): сервисный токен `hub`. Хаб называет агента только в
  `tools/call`; `initialize`, `notifications/initialized` и `tools/list` каталога идут без
  заголовка и проходят (они лишь открывают сессию и показывают пять инструментов), а вызов
  без `claude-duet` или `dot` отклоняет `telegram_hub_tools._call`. Если агент назван, при каждом
  запросе `hub_agent_may` читает базу (`connector_on` — выключатель): строка `personal/telegram` включена и указывает на
  `/mcp/telegram-hub` (это и есть выключатель коннектора), агент включён, его `allow` покрывает
  `personal/telegram` (`*` тоже). Снятие права, `enabled=false` у агента или у строки действует со
  следующего вызова; кэша нет. Остальные агенты — 403, OAuth-грант и токен комнаты — 401.
- Инструменты (`register_telegram_hub_tools`, отдельный сервер, не общий с OAuth-коннектором): ровно пять —
  `telegram_chats`, `telegram_history`, `telegram_search`, `telegram_send_prepare`,
  `telegram_send_status`. Прямой отправки (`telegram_send`) и правил (`telegram_rule_*`) нет.
- Внутренний путь `ingestor-telegram` `POST /hub/{operation}`: `X-Internal-Secret` и агент
  хаба; права читает `hub_grant` из тех же таблиц на каждой операции (`HubCaller` в `duet_usage`
  заменяет OAuth-токен, квоты и журнал те же, в `args` лишь имя агента, без текста).
  `telegram_send_status` видит отправку только того агента, что её подготовил.
- Отправка только `prepare`: владелец жмёт «Отправить» в боте Веры. Ожидающая отправка живёт в
  семействе `hub:<агент>:<поколение строки>:<поколение агента>` (`hub_family`, `family_agent`).
  Поколение — столбец `access_generation` (миграция 109): у строки `hub_upstreams` его меняет
  триггер БД при смене `enabled`, `url` или `transport`, у `hub_agents` при смене `enabled` или
  `allow`; значение берётся из общей последовательности и не повторяется (health и прочие правки его не
  трогают). `family_may_send` для hub-семейства вызывает `family_current`: оба поколения равны
  текущим (`connector_generation`, `agent_generation`), строка включена, права агента на месте.
  Поэтому отзыв строки или прав агента навсегда отзывает подготовленные и согласованные отправки
  (`revoked`): повторное включение или повторная выдача прав их не оживляет; новый `prepare` работает
  (в `request_id` входит и семейство). Откат миграции 109 сначала помечает `revoked` все ждущие
  (`pending`, `approved`) отправки hub-семейства и стирает их текст, затем удаляет столбцы, триггеры и
  функцию; последовательность остаётся, повторный накат продолжает счёт и старых поколений не выдаёт.
  Строки, агенты и прочие отправки не затрагиваются.
- Идемпотентность: `request_id` обязателен у `telegram_send_prepare`; ключ строки —
  `prepare_key(семейство, request_id)`, повтор возвращает первую отправку и ничего не добавляет,
  тот же `request_id` с другим текстом — `409 request_id_reused` (`RequestIdReused`).
  Повтор находится до `usage.reserve` (`same_request` сверяет получателя и текст): квоту не тратит и в Telegram не ходит.

## Google в хабе — Gmail и основной календарь

Токены Gmail уже у Веры и расшифровываются только в `ingestor-gmail` (`gmail_accounts`, область
`gmail.readonly`). Поэтому чтение идёт там же, а апстрим `personal/google` — обычный HTTP:
`http://mcp:8000/mcp/google-hub` (внутренний хост `mcp`, значит заголовок `X-Vera-Hub-Agent`
уходит), bearer — сервисный токен `hub`. Снаружи путь закрыт в nginx
(`location = /mcp/google-hub` → 404). Контейнер `mcp` не получает ни
`TOKEN_SECRET`, ни клиентских секретов Google.

- Вход (`BearerAuthMiddleware._google_hub`): как у Telegram. `initialize` и `tools/list` идут без
  агента, вызов без `claude-duet` или `dot` отклоняет `google_hub_tools._call`; названный агент
  проверяется `hub.google.hub_agent_may` (выключатель — `connector_on`) на каждом запросе: строка
  `personal/google` включена и указывает на `/mcp/google-hub` (это и есть выключатель), агент
  включён, его `allow` покрывает `personal/google`. Кэша нет. Остальные агенты — 403, токен
  комнаты и OAuth-грант — 401.
- Инструменты (`register_google_hub_tools`, отдельный сервер): четыре с `readOnlyHint` —
  `gmail_accounts`, `gmail_search`, `gmail_read`, `calendar_events`. Они только пересылают вызов (`gmail_client` — HTTP-клиент к ingestor; в тестах его подменяют).
- Внутренний путь `ingestor-gmail` `POST /hub/{operation}` (`ingestor_gmail.hub_http`, поднимается
  рядом с поллером на :8000 через `start_hub_server`, наружу не публикуется): `X-Internal-Secret` (`INTERNAL_SECRET`) и агент
  хаба из `HUB_AGENTS`; права из тех же таблиц читаются заново на каждой операции, поэтому
  выключение строки или снятие `allow` действует со следующего вызова, и на открытой сессии.
  Операции `accounts`, `search`, `read`, `calendar_events`. К Gmail только GET и обмен refresh-токена через
  `google_client` (в тестах его подменяет мок). В `mcp_audit` пишется лишь агент и операция
  (`target_kind=google_hub`), без запроса и текста.
- В списке и при поиске или чтении доступны только активные личные ящики. Исключаются адреса
  проекта IT STEP по правилам аккаунтов и по явному членству аккаунта в проекте.
- Ошибки — коды причины (`google_declined`, `google_unavailable`, `google_http_<n>`), без тела
  ответа Google, токенов и текста писем. Письмо отдаётся как данные: заголовки From/To/Cc/Subject/
  Date, текст до 8000 знаков.
- `calendar_events` читает только события основного календаря. Доступ требует отдельного согласия.
- Отправки и записи нет вовсе (ни `send`, ни черновиков, ни меток): письмо наружу пойдёт только
  отдельным шагом через согласование владельцем, как отправка Telegram.
- Включение после выката: в `/hub` у `personal/google` задать URL `http://mcp:8000/mcp/google-hub`,
  секретом — сервисный токен `hub`, включить и добавить `personal/google` в `allow` Duet и DOT.
  По умолчанию строка выключена, поэтому ничего не работает.

### Отдельное согласие на чтение Календаря

В карточке Google личного хаба ссылка «Подключить Google Календарь для чтения» ведёт
на `/sources/calendar/connect` в дашборде. После входа владельца `calendar_start`
(`/api/calendar/start`) запрашивает `calendar.readonly`, `userinfo.email` и `openid`,
чтобы проверить личный аккаунт. В запросе отключено объединение ранее выданных прав.
Общий зарегистрированный адрес `/api/gmail/oauth/callback` направляет ответ Calendar
в `calendar_callback`. Нужны сессия владельца, подписанный state на десять минут
и PKCE того же браузера. Gmail сохраняет прежний набор разрешений и свой обработчик.

`calendar_scopes_ok` отклоняет лишние права при выдаче и обновлении токена.
`personal_calendar_account` исключает служебные аккаунты по правилам проекта и явному
членству при подключении и каждом чтении. Проба `events.list` получает только поле
`kind`. После успеха в `console_secrets` под ключом `personal_google_calendar`
сохраняются вместе зашифрованные адрес и refresh-токен. Запись сверяет поколение
секрета. Старый ответ, отказ или ошибка проверки сохраняют прежнее подключение.
Авторизация не меняет `gmail_accounts`, выключатель коннектора или права агентов.

При отказе `calendar_callback` сообщает, на каком этапе остановилось подключение. Журнал
получает только служебный код отказа и, если он есть, HTTP-статус Google. Для отключённого
Calendar API и отказа при проверке аккаунта предусмотрены отдельные сообщения.
Адрес аккаунта, код авторизации, токены и содержимое ответа Google в этих записях отсутствуют.

Для `calendar_events` задайте `time_min` и `time_max` в RFC3339 с часовым поясом,
интервал до 31 дня, `limit` от 1 до 20 (по умолчанию 10). Продолжение страницы
принимает `next_page_token` через `page_token`. В ответе только идентификатор, тема,
место, статус, начало и конец события. Текст события считается недоверенными данными.
Без согласия возвращается `calendar_consent_required`. Операции записи отсутствуют.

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
| Personal | `personal/google` | код готов, выключен | Gmail только чтение для Duet и DOT через `http://mcp:8000/mcp/google-hub`; календаря нет (раздел «Google (Gmail) в хабе») |
| Personal | `personal/telegram` | код готов, включается после выката | `http://mcp:8000/mcp/telegram-hub`, сервисный токен `hub`; только Duet и DOT, без прямой отправки (раздел «Telegram в хабе») |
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
- **Права хаба.** Инструменты видны агентам, которым выдан `aib` или `aib/broker` в `allow`.
  Ответ на вызов также зависит от скоупа отдельного ключа Брокера.
- **Совместимость с Брокером.** `/management/health` и ручки очередей требуют выпущенный B2.
  `usage` следует своему скоупу `usage:read`; старый Брокер без маршрута отвечает 404.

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
| `shared/vera_shared/hub/repo_agents.py` | `list_agents`, `create_agent`, `update_agent`, `rotate_agent`, `agent_by_token`, `agent_rights`, `touch_agent`, `insert_call`, `recent_calls` |
| `services/mcp-hub/src/vera_hub/app.py` | `build_app`: `/hub/mcp`, `/healthz`, `/hub/status`, lifespan с `health_loop` |
| `services/mcp-hub/src/vera_hub/rpc.py` | `HubRpc` (`handle`), `error` — JSON-RPC-ответ с ошибкой |
| `services/mcp-hub/src/vera_hub/auth.py` | `AgentAuth` (`resolve`), `AgentCtx` (`tools_mode`), `agent_for_bearer`, `cacheable` |
| `services/mcp-hub/src/vera_hub/upstreams.py` | `Registry` (`upstreams`, `find`, `call`, `close`), `Upstream` (`of`, `blocker`), `Client`, `internal_hosts` |
| `services/mcp-hub/src/vera_hub/upstream_http.py` | `HttpUpstream` (`request`) |
| `services/mcp-hub/src/vera_hub/upstream_stdio.py` | `StdioUpstream` (`request`) |
| `services/mcp-hub/src/vera_hub/catalog.py` | `Catalog` (`refresh`, `cached`, `tool_spec`, `ensure`, `tools_for`), `prefixed` |
| `services/mcp-hub/src/vera_hub/lazy.py` | `META_TOOLS`, `catalog_mode_on`, `catalog_view` |
| `services/mcp-hub/src/vera_hub/meta.py` | `MetaTools` (`fresh`, `hub_catalog`, `hub_tools`), `tool_result` |
| `shared/vera_shared/hub/repo_sources.py` | `record_source_call`, `report_useful`, `helps_with` (миграция 104) |
| `services/mcp-hub/src/vera_hub/response_cache.py` | `ResponseCache` (`get`, `put`, `generation`, `drop_upstream`), `response_cache_on`, `read_only`, `cache_key` |
| `services/mcp-hub/src/vera_hub/health.py` | `health_loop`, `check_all`, `interval_s`, `stored_error` |
| `services/mcp-hub/src/vera_hub/calls.py` | `record_call`, `record_source`, `drain_calls` |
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
`test_hub_lazy.py` (режим каталога H2), `test_hub_response_cache.py` (кеш ответов H2),
`test_hub_oauth.py` (вход Duet и DOT по OAuth-гранту),
`test_hub_admin.py` (админка, атрибуция `hub/<агент>`), `test_hub_hardening.py`
(редиректы, логи, stdio-читатель, встречные запросы — находки ревью),
`test_hub_broker.py` (коннектор Брокера: скоупы, утечки, запись по флагу, права через хаб, stdio).

### Проверка в Пульте

В разделе «Хаб MCP» владелец добавляет категорию и выбирает её при создании или правке коннектора. На экране показаны категория, число инструментов, время последней проверки и последнего успеха. Тема SSE «hub» обновляет список и счётчик на рабочем столе через общий запрос статуса.

Кнопка «Проверить сейчас» вызывает POST /console/api/hub/check. Обработчик check_connector принимает Connector с проектом и именем включённого коннектора. Подпись check_signature связывает внутренний запрос с идентификатором и временем на 30 секунд. Сервис Хаба выполняет check_one через тот же каталог, что и плановая проверка. Команды инструментов не вызываются, ключи остаются на сервере.
