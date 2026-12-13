# Пульт my.zapleo.com (Офис v2, P7)

Оконный рабочий стол владельца поверх той же очереди, что у MCP комнаты и `/tasks`.
Своих таблиц и правил у пульта нет: этап считает `room/attention`, действия — функции
`dashboard/tasks_service`, реестр и ограничители приходят из портов следующих этапов.

## Где живёт

Пакет `services/dashboard/src/dashboard/console/` внутри контейнера дашборда: тот же
доступ к БД и те же функции владельца, без нового сервиса и без лишней памяти на
общем сервере. Статика — обычные ES-модули без сборки (`console/static/`).

| Адрес | Что |
|---|---|
| `my.zapleo.com/…` | nginx `infra/nginx/my.zapleo.com.conf` → `127.0.0.1:8003/console/…` |
| `dima.veranda.my/console-sso` | выдача одноразового кода входа |

Подключение — `mount_console(app)`.

## Вход

Виджет Telegram привязан к одному домену на бота (`dima.veranda.my`), поэтому пульт
входит через дашборд:

1. `console_login` (`/console/login`) кладёт nonce в cookie и ведёт на
   `console_sso` с `state_of(nonce)` = sha256.
2. Нет сессии дашборда — `state` (только 64 hex, проверка `is_state`) уходит в cookie,
   владелец входит виджетом, `tg_login` возвращает на `/console-sso`. Адрес возврата
   из запроса не берётся.
3. `issue_code` подписывает код на 60 с. Он уходит во **фрагменте**
   `/auth/callback#code=…`: фрагмент не отправляется на сервер, поэтому кода нет в логах
   uvicorn, nginx и Cloudflare. Страница `callback_page` (`console_callback_page`,
   `static/js/callback.js`) стирает фрагмент и отправляет код телом `POST`.
4. `console_callback` (тело `CodeBody`) требует ту же страницу (same-origin), тот же nonce и строгий
   формат и время claims (`code_matches`; мусор — 4xx), затем **гасит код**:
   `redeem` вставляет sha256 кода в `console_sso_redemptions` (миграция 072,
   `ConsoleSsoRedemptionRow`). Первичный ключ пропускает только первое предъявление,
   в том числе из параллельных запросов и после перезапуска. Нет таблицы — 503, входа нет.
5. `set_session` ставит `vera3_console`.

Сессия пульта отдельная от дашбордовой: `HttpOnly`, `Secure`, `SameSite=Lax`; бездействие
24 ч, всего не дольше 7 дней (`session_times`), перевыпуск раз в час (`require_console`).
`console_logout` — только со страницы пульта. Выход из пульта не разлогинивает дашборд.
Подпись — `sign` / `read_signed` на `TOKEN_SECRET`; `is_owner_session` проверяет cookie
дашборда. Базовые адреса: `console_base_url` (`CONSOLE_BASE_URL`),
`dashboard_base_url` (`DASHBOARD_BASE_URL`).

Все приватные ответы (`/console…`, `/console-sso`, `/api/tg_login`, включая отказы) идут с
`Cache-Control: no-store` и `Referrer-Policy: no-referrer` — `PrivateNoStore`, `is_private`.
Статика идёт с `no-cache`: после деплоя браузер перепроверяет файлы, а не держит старый JS.

Страницы `login_page` / `shell_page` отдаются с CSP `default-src 'self'`; текст задач
рисуется только через `textContent` и проходит `redact_view` / `redact_tree`.

## API

Все ответы типизированы в `console/contracts.py`; `Availability` помечает то, чего ещё нет. Чтение — `console/routes.py`
(`console_index`, `get_queue`, `get_task`, `get_executors`, `get_sla`, `get_guards`, `get_stream`),
изменения — `console/actions.py`: сессия пульта плюс `require_same_origin`.

| Метод и путь | Ответ / тело | Откуда данные |
|---|---|---|
| `GET /console/api/queue?tab=work\|me\|done[&area=work\|personal]` | `QueueView` из `QueueItem` | `queue_view` → `load_tabs`, `queue_item`, `area_of` |
| `GET /console/api/overview` | `Overview`: `HourFlow`, `Executor`, `ActiveTask`, `SlaDay` | `get_overview` → `overview` |
| `GET /console/api/tasks/{room}/{id}` | `TaskCard` (`EventView`, `QuestionView`, `AnswerView`, `Holder`) | `task_card` → `load_detail` |
| `POST …/{id}/answer` | `AnswerBody` | `answer` |
| `POST …/{id}/actions/{continue\|snooze\|pause\|resume\|wait_resolve\|cancel}` | `ReasonBody` | `task_action` |
| `GET /console/api/executors` | `ExecutorsView`: `LeaseHolderView`, `InstanceView`, `RegistryView` | `executors_view` → `live_leases`, `recent_instances` |
| `GET /console/api/sla?days=1..90` | `SlaView` | `sla_view` → `created_and_first_claim`, `summarize` |
| `GET /console/api/guards` | `GuardsView`: `Guard`, `GuardChange`, `GuardHit` | порт `GuardStore.view` |
| `POST /console/api/guards/{key}` | `GuardBody` | `set_guard` → `set_mode` |
| `POST /console/api/guards/{key}/rollback` | `RollbackBody` | `rollback_guard` → `rollback` |
| `GET /console/api/stream[?after=N]` | `text/event-stream`: `hello` / `change` / `resync`, пульс | `get_stream` → `change_stream` → `last_event_id`, `events_after` |
| `GET\|POST\|DELETE /console/api/sites/cloudflare` | `CfConnection` (токена в ответе нет) | `cloudflare_status`, `cloudflare_connect`, `cloudflare_disconnect` → `cf_connect` |

`QueueItem.asks_owner` — у задачи есть настоящий вопрос владельцу (состояние `needs_owner` без
проверки доставки голосом); только такие задачи дают кнопку «Ответить» и число на значке
«Главной». `state_since` — с какого момента задача в этом состоянии («нет движения 2 ч»).
У готовых и отменённых задач действий нет.
`QueueItem.janitor` (`JanitorNote`) — последний вердикт сторожа карточек за 7 дней
(`janitor_notes`, [office-janitor.md](./office-janitor.md)): `verdict`, `verdict_label`,
`reason`, `applied` (false — только «сделал бы»). Карточка канбана показывает его строкой
«Сторож сделал бы: …»; карточка — в `item.janitor`.

### Работа и личное (`QueueItem.area`)

`QueueItem.area` — `work` (IT STEP) или `personal`; правило — `console/areas.py`
(`area_of`, `load_rules`, `AreaRules`, тип `Area`), без своих таблиц. Это **только фильтр
отображения** в пульте — не права доступа и не граница сводок. Задача рабочая, если

1. `task_id` начинается на `WORK_TASK_PREFIXES` (`SIN-`, `SINOS-`, `STEP-`, без учёта
   регистра), или
2. `project` совпадает с именем из `WORK_PROJECTS` — сравнение без регистра, пробелов, `-`,
   `_` и точек (`IT STEP` = `it-step` = `ItStep`), или
3. в `refs` (поле `ref`) или `paths` есть адрес рабочего хоста из `WORK_HOSTS`
   (`AreaRules.is_work_host`): домен (`itstep.org`) — сам он или его поддомен
   (`lms.itstep.org`); метка без точки (`gitlab`) — первая часть имени хоста
   (`gitlab.itstep.org`, `git@gitlab.com:…`). `itstep.org.example`, `evil-itstep.org`,
   `mygitlab.io`, `notgitlab.com` своими не считаются, или
4. в `paths` есть папка с именем рабочего проекта (`D:/Projects/SintOS/…`). Имена короче
   5 знаков (`SIN`, `STEP`) как папки не считаются: `src/step/` встречается где угодно.

Всё остальное (GitHub `zapleoceo`: Vera, SIM, AIbroker, Veranda, zapleo, Office, задачи
без проекта) — `personal`.

| Список | По умолчанию | Переопределение (env дашборда, через запятую) |
|---|---|---|
| `WORK_PROJECTS` | `IT STEP`, `SintOS`, `SINOS`, `Sintegrum`, `Sinregrum`, `SinHRM`, `Lamas`, `Stepan`, `Stepan2`, `SIN`, `STEP`, `ИИ-звонилка` | `CONSOLE_WORK_PROJECTS` (`WORK_PROJECTS_ENV`) |
| `WORK_HOSTS` | `gitlab`, `itstep.org`, `itstep.atlassian.net` | `CONSOLE_WORK_HOSTS` (`WORK_HOSTS_ENV`) |

Переменная заменяет список целиком; пустая — остаются умолчания. Читается на каждый
запрос (`load_rules`). `?area=work|personal` у `GET /console/api/queue` оставляет в
списке **и в `counts`** только эту область; другое значение — 422, без параметра — все.

Сводка (`console/overview.py`, SQL — `overview_repo.py`: `created_since`, `done_since`,
`last_seen`, `writer_kinds`) считается в Python, чтобы запросы были одинаковы для SQLite и Postgres:

- `flow` — сколько задач поставлено и закрыто по часам за сутки;
- `executors` — кто держит аренду (`busy`), был активен за 15 минут (`online`) или дольше
  (`offline`), что держит и сколько закрыл за неделю. Кто исполнитель, решает
  `console/writer_kind.py` (`is_executor`) по роду автора из журнала (миграция 079,
  [agent-room.md](agent-room.md#род-автора-события-source_kind-миграция-079)):
  `writer_kinds` собирает все явные `source_kind` имени за 7 дней. Имя — НЕ исполнитель,
  только если каждый его явный род в окне `service` или `test`; хоть одно событие `agent`
  или `human` — исполнитель (один принципал может и обслуживать, и работать). Это правило
  и для сводки, и для держателей аренды на экране «Исполнители». Род — только подпись для
  отображения, прав не даёт.
  Зарезервированные имена системы (`NOT_EXECUTORS`: owner, office_dashboard, veranda_bot,
  system) не исполнители при любом роде. **Запасной путь** — только для имён без явного
  рода (строки до 079): `e2e`, `smoke`, `watchdog` и префиксы `e2e-`, `smoke-`, `watchdog-`
  (`LEGACY_SERVICE_PREFIXES`, без учёта регистра; `smokey` остаётся исполнителем);
- `sla_days` — доля задач, взятых за 15 с, по дням за две недели.

## Экраны

Правило одно: каждый элемент отвечает на «что мне сделать» или «что идёт не так».
Заголовок — вывод, а не название; одна крупная цифра — одно число из одного источника;
на экране не больше одного графика; без рамок-плиток, полос прогресса и декоративных
иконок. Цвет выделяет только вопрос владельцу и проблемные статусы.

| Экран | Что на нём |
|---|---|
| Главная (`home.js`) | Вывод («Тебя ждёт 1 вопрос» / «Ничего не ждёт тебя») и одна фраза о проблеме; вопросы с полем ответа; три цифры — застряли, в работе, закрыто за сутки; «Что идёт не так» — до трёх застрявших задач ссылками; график потока с выводом в заголовке; строка-факт: у кого задачи в аренде (или «Нет задач с активной арендой») и от кого нет событий больше 15 минут. Вопросы и формы ответа — только со статусом `open`: `answered` уже ждёт исполнителя |
| Задачи (`tasks.js`, `kanban.js`, `css/kanban.css`) | Канбан, см. ниже |
| Задача (`task.js`) | Открытый вопрос с полем ответа, что сделано и что дальше, действия по статусу с подписанным полем причины, ход работы; служебное — в раскрытии |
| Исполнители (`executors.js`) | «Работают N из M», кто что держит, один график — сколько каждый закрыл за неделю |
| Ещё (`more.js`) | Скорость захвата (`sla.js`), Сайты, Настройки, Выйти |

Канбан «Задачи» — пять колонок: «Ждёт тебя» (группа `me`: вопрос владельцу, проверка,
решение после recover) → «Новые» (`unassigned` — никто не взял) → «В работе» (группа `work`)
→ «Застряло» (`stale_progress`, `lease_expired`) → «Готово (сегодня)» (`done` за 24 ч, как в
сводке). Данные — тот же `snapshot()` из `store.js`, что у «Главной», через `liveView`:
живые обновления доходят сами. Карточка — название, проект простым текстом (без цвета по
проекту), исполнитель, возраст задачи; щелчок открывает карточку задачи, действия — там.
В заголовке колонки — число, пустая колонка — бледный прочерк. Над доской — переключатель
«Все / Работа / Личное» (по `QueueItem.area`) и выбор проекта (проекты выбранной области,
«без проекта» отдельно); выбор хранится в `localStorage` (`console.kanban`), смена области
сбрасывает проект. Колонки рядом с горизонтальной прокруткой; уже 1024 px — одна колонка
на ширину экрана со свайпом (`scroll-snap`), прокрутка доски переживает автообновление.
Ссылка «и ещё N» с «Главной» открывает доску на колонке «Застряло».

На столе «Главная» — сам рабочий стол без рамки; разделы открываются окнами поверх. В
нижнем меню четыре пункта: Главная, Задачи, Исполнители, Ещё.

## Что настоящее, а что ждёт этапов

| Экран | Сейчас | Ждёт |
|---|---|---|
| Главная, задачи, карточка, действия | боевые `room_tasks` и события | — |
| Исполнители | живые аренды и экземпляры (`room_lease_instances`) | E1: `ExecutorRegistry.snapshot` → `ExecutorEntry` |
| SLA | первый `claimed` на задачу; отменённые и проект Sandbox не считаются, незахваченная моложе 15 с не в выборке | E4: считать `office_accept` |
| Настройки | ограничители E7 (`office_guards`): пять правил каталога, журнал «сработал бы», история с откатом | E7: «блокирует» — когда у правила появится доверенный адаптер |

Порты и заглушки — `console/ports.py` (`PendingExecutorRegistry`, `NotAvailable`,
`GuardConflict`, `GuardNotFound`), подмена — `console/deps.py` (`executor_registry`,
`guard_store`). Интерфейс по `available=false` пишет, какого этапа ждать, и ничего не
выдумывает.

Ограничители — `PolicyGuardStore` (`console/guards.py`) поверх
`vera_shared.office.policy.settings` (см. [office-guards.md](office-guards.md)): свои правила
пульт не хранит. Изменения пишутся от имени `owner`; устаревшая версия — 409, ключ вне
каталога (auth, ACL) — 404, «блокирует» у правила без доверенного адаптера сервер отклоняет —
422, а экран показывает этот режим недоступным и объясняет почему. `GuardsView.hits` —
последние 50 строк журнала «сработал бы» (`GuardHit`: правило, кто, действие, задача,
причина); история — до 20 версий на правило, откат — новая версия.

## Сайты

Окно показывает Cloudflare Web Analytics: визиты, просмотры, топ страниц, источников и
стран, Core Web Vitals (p75) за 1/7/30 дней; первым открывается `zapleo.com`, остальные
сайты аккаунта — из списка. `GET /console/api/sites?host=&days=` (`get_sites`) →
`SitesView` (`Count`, `Vitals`, `sites_contracts.py`).

Порт `SiteAnalytics.report` (`console/sites.py`, подмена — `site_analytics`): без токена —
`NotConnectedAnalytics` с подсказкой, с ним — `CachedRumAnalytics` (кэш 10 минут в памяти
процесса, `get_analytics`; адаптер пересоздаётся, когда меняется отпечаток токена).
`CF_ANALYTICS_ACCOUNT` меняет аккаунт. Токен берётся `current_token`: сначала введённый в
пульте, затем `CF_ANALYTICS_TOKEN` из `vera3/infra/.env`.

**Подключение из пульта.** Секция «Cloudflare» в окнах «Сайты» и «Настройки»
(`static/js/views/cloudflare.js`, `cloudflareSection`): поле токена `type=password`,
кнопки «Подключить», «Заменить» (если токен задан на сервере) и «Отключить».
`POST /console/api/sites/cloudflare {token}` (`cf_routes.py`: сессия владельца —
`require_console`; тело читается вручную, чтобы ошибка валидации не вернула введённое
значение). `POST` и `DELETE` дополнительно требуют `require_console_origin`: заголовок
`Origin` обязан совпасть с `CONSOLE_BASE_URL` по схеме, хосту и порту (`_origin_key`).
`Sec-Fetch-Site` этой проверки не заменяет и не разрешает противоречащий `Origin`; без
`Origin` — 403. `cf_connect.connect` проверяет формат, наличие
`TOKEN_SECRET`, затем `cloudflare_verify.verify`: токен активен (`/user/tokens/verify`,
для токена аккаунта — `/accounts/{id}/tokens/verify`) и читает аналитику (пробный
`traffic_query` за сутки). Удачный токен шифруется `vera_shared.crypto` ключом
`TOKEN_SECRET` (в `.env` сервера, не в БД) и пишется в `console_secrets` под именем
`cloudflare_analytics` (миграция `078_console_secrets.sql`, модель `ConsoleSecretRow`,
SQL — `secrets_repo`: `read`, `generation`, `write_if`, `clear`). Наружу — только
`CfConnection` (`connected`, `source` = `console`\|`server`, `verified_at`,
`server_fallback`).

**Гонка подключения.** Проверка у Cloudflare идёт до записи, поэтому у строки есть
`generation` — версия намерения. `connect` запоминает поколение до проверки и пишет
только при том же поколении (`write_if`, compare-and-set); `disconnect` (`clear`)
оставляет строку с пустым значением и поднимает поколение. Старое «Подключить» после
«Отключить» или после более позднего «Подключить» получает 409 «Пока токен проверялся,
подключение изменили» и ничего не пишет. Отказы (`ConnectRefused`,
`TokenRejected`, `REFUSALS`) — фиксированные фразы: неверный формат и непринятый токен —
422, нет права на аналитику — 422, Cloudflare не отвечает — 502, нет `TOKEN_SECRET` — 503,
устаревшее намерение — 409.
Ни токен, ни текст Cloudflare не пишутся ни в ответ, ни в лог; в лог — только HTTP-код.
Ответ провайдера — не контракт: форма JSON проверяется (`_dig`, `parsed` в
`cloudflare_rum.py`, объект и `result` в `cloudflare_verify`), и неожиданная форма даёт тот
же нормализованный отказ (`REFUSED`, «токен не принят» или «не читает аналитику»), а не 500.
`DELETE` убирает токен пульта. Если в `.env` есть свой токен (`server_fallback`), кнопка
называется «Убрать токен пульта» с подписью, что снова заработает токен сервера;
иначе — «Отключить».
Токен из пульта в браузер не попадает никогда.
Без токена исходящих запросов нет. Отказ Cloudflare отдаётся в браузер одной из двух
фиксированных фраз — `UNAVAILABLE` («Cloudflare недоступен», 502) или `REFUSED`
(«Cloudflare отклонил запрос»; так же в `vitals_error`). Текст провайдера не попадает ни в
ответ, ни в лог: в лог на WARNING пишутся только HTTP-код и категория отказа.

Запросы — `console/cloudflare_rum.py` (`CloudflareRum.account`, `traffic_query`,
`vitals_query`, `parse_traffic`, `parse_vitals`, `counts`, ошибки — `AnalyticsError`);
боты исключены, отказ по Web Vitals не прячет посещаемость.

**Не проверено на живом API:** официальная документация не описывает RUM-датасеты. Имена
полей и то, что времена приходят в микросекундах, нужно сверить интроспекцией после
появления токена.

Окна Брокер, SIM, Вера и проекты пока не заведены: новое окно — файл в
`static/js/views/` и запись в `static/js/apps.js`.

## Адаптив

От 1024 px — окна (`shell/windows.js`): перетаскивание, размер, положение в
`localStorage`. «Главная» — фон стола; первое окно без сохранённого места занимает
правые 70%, остальные открываются у правого края лесенкой; окно разворачивается кнопкой
или двойным щелчком по заголовку. Уже — одна полноэкранная панель и нижняя навигация (`shell/panels.js`).
Экраны и действия общие. Видимые экраны обновляются сами (см. «Живые обновления») и не
затирают набранный текст.

## Живые обновления

Страницу не нужно перезагружать: `static/js/live.js` (`startLive`) держит `EventSource` на
`api/stream`, и любое событие журнала `room_task_events` (взятие, прогресс, вопрос, ответ,
действие владельца, закрытие) перечитывает видимые экраны — открытые окна стола или текущую
панель — тем же `liveView.refresh({ keepInput: true })`: экран с непустым или
сфокусированным полем не перерисовывается, прокрутка сохраняется. События в пределах 250 мс
сливаются в одно обновление; скрытая вкладка ничего не грузит и обновляется при возврате.

Сервер (`console/live.py`, SQL — `live_repo.py`) раз в 2 с делает один индексный запрос по
`id` журнала и отдаёт только курсор — сигнал «обновись», без адресов и текста задач
(кадр собирает `sse_frame`). Журнал читается в том же контуре видимости, что очередь:
событие учитывается, только если его задача есть в `room_tasks` (`live_repo`, тот же
источник, что `tasks_repo.all_tasks`):

```
retry: 3000
id: 41
event: hello
data: {"cursor":41}

id: 43
event: change
data: {"cursor":43}

: ping
```

- `id` — последний id журнала; браузер возвращает его в `Last-Event-ID`, а `live.js` при
  своём переподключении — в `?after=N` (`parse_cursor`; заголовок главнее). Пропущенное за
  обрыв приходит одним `change` сразу после `hello`.
- Отстал больше чем на 200 событий или курсор больше последнего id (другая база) — `event: resync` с новым курсором: клиент перечитывает всё видимое.
- id выдаётся до коммита, поэтому 64 id ниже курсора перечитываются каждый тик: поздно
  закоммиченная транзакция не теряется.
- Пульс `: ping` — раз в 15 с без событий (держит nginx `proxy_read_timeout 60s` и
  Cloudflare). Заголовок `X-Accel-Buffering: no` выключает буфер nginx без правки
  конфига. Поток заканчивается, когда браузер отключился (`request.is_disconnected`).
- Не больше 8 потоков на процесс (`stream_slot_free`), сверх — 503 с `Retry-After: 30`.
  Без сессии — 401, как у всего `/console/api`.
- Сессия перепроверяется перед каждым чтением журнала (`allowed` в `change_stream` —
  `session.session_times` по куке запроса): истекла — поток закрывается.
- **Выход — локальный, из вкладок.** «Выйти» — `signOut` (`static/js/signout.js`): сразу
  закрывает поток этой вкладки (`stopLive`), затем `POST /console/logout` удаляет куку и шлёт
  `signed-out` в `BroadcastChannel`; другие вкладки того же браузера (`watchSignOut`)
  закрывают свой поток и перезагружаются на страницу входа. **Серверного отзыва конкретного
  входа нет:** копия куки остаётся действительной до своего срока, а поток вкладки, до
  которой сообщение не дошло, — до предела ниже. Серверный отзыв (sid в куке, таблица
  отзывов) — отдельная задача `console-session-revoke-20261213`.
- **Предел для оторванной вкладки.** Если вкладка недоступна (сон, обрыв сети) и сервер не
  видит отключения, поток всё равно живёт не дольше `MAX_STREAM_S` = 10 мин: затем сервер
  закрывает его, а браузер переподключается и проходит `require_console` заново.

Клиент переподключается с задержкой 1 → 2 → 4 … 30 с (со случайным разбросом). После трёх
неудач подряд или без `EventSource` в браузере — опрос раз в 10 с (сброс кэша `store.js` и
перерисовка), а поток пробуется дальше; первое `hello` выключает опрос.

Индикатор: любой элемент `[data-live-status]` получает `data-state` = `online` |
`reconnecting` | `polling` и `title` «на связи» / «переподключение…» / «обновление раз в 10 с»
(`paintStatus` — для элементов, добавленных позже; состояние также в
`<html data-live="…">`). `static/css/live.css` рисует точку: зелёную — на связи, жёлтую —
иначе. Пока нет панели задач, точка стоит в конце нижнего меню.

## Проверки

`tests/unit/test_console_auth.py`, `test_console_api.py`, `test_console_overview.py`,
`test_console_sites.py`, `test_console_cf_connect.py`, `test_console_areas.py` (правило
области и фильтр `?area=`), `test_console_stream.py` (поток: 401, `change` после правки,
догон по `Last-Event-ID`, `resync`, пульс, отключение, лимит 503, закрытие при истёкшей
сессии и по сроку жизни, события вне очереди не видны), общий `console_kit.py`;
`test_console_browser.py` — Chromium на 375/768/1280 (job `console-e2e`,
локально `python -m playwright install chromium`; снимки — в `CONSOLE_SHOTS`), включая
колонки канбана, переключатель области с запоминанием, открытие карточки с доски и
обновление экрана без перезагрузки с сохранением набранного ответа.

## TLS и выкладка

Пульт управляет всем Офисом, поэтому участок Cloudflare → сервер тоже шифрован. На
сервере уже есть сертификат Cloudflare Origin CA на `*.zapleo.com` и открытый только для
Cloudflare порт 8443 (так работают sim и lbot): новый выпуск и автопродление не нужны.

`infra/nginx/my.zapleo.com.conf` отдаёт пульт только на 8443. Порт 80 отвечает
редиректом на https, а https-запросу, пришедшему по 80 (правил Cloudflare ещё нет), —
503: по нешифрованному участку пульт не открывается.

Порядок:

1. Бэкап БД, затем `scripts/apply_migration.sh infra/migrations/072_console_sso_redemptions.sql`.
2. Мёрж — код едет обычным деплоем дашборда.
3. Включить vhost (команды в шапке конфига), проверить `nginx -t`.
4. В Cloudflare только для `my.zapleo.com`: запись `A` на сервер (proxied), Origin Rule
   `(http.host eq "my.zapleo.com" and ssl)` → порт 8443, Configuration Rule
   «SSL: Full (strict)». Режим зоны и другие поддомены не меняются.

Откат — убрать симлинк и перечитать nginx.
