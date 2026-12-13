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
(`console_index`, `get_queue`, `get_task`, `get_executors`, `get_sla`, `get_guards`),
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

`QueueItem.asks_owner` — у задачи есть настоящий вопрос владельцу (состояние `needs_owner` без
проверки доставки голосом); только такие задачи дают кнопку «Ответить» и число на значке
«Главной». `state_since` — с какого момента задача в этом состоянии («нет движения 2 ч»).
У готовых и отменённых задач действий нет.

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
`last_seen`) считается в Python, чтобы запросы были одинаковы для SQLite и Postgres:

- `flow` — сколько задач поставлено и закрыто по часам за сутки;
- `executors` — кто держит аренду (`busy`), был активен за 15 минут (`online`) или дольше
  (`offline`), что держит и сколько закрыл за неделю; служебные отправители журнала
  (`NOT_EXECUTORS`, включая `e2e`, `smoke`, `watchdog`, а также имена на `SERVICE_PREFIXES` —
  `e2e-`, `smoke-`, `watchdog-`, только с дефисом и без учёта регистра; проверка `is_executor`)
  не исполнители. Похожие имена без дефиса (`smokey`) остаются исполнителями;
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

Порт `SiteAnalytics.report` (`console/sites.py`, подмена — `site_analytics`): без
`CF_ANALYTICS_TOKEN` — `NotConnectedAnalytics` с подсказкой, с ним — `CachedRumAnalytics`
(кэш 10 минут в памяти процесса, `get_analytics`). `CF_ANALYTICS_ACCOUNT` меняет аккаунт.
Токен — только на сервере, в `vera3/infra/.env`; в браузер и в тексты ошибок не попадает.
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
Экраны и действия общие. Видимые экраны обновляются раз в 15 с и не затирают
набранный текст.

## Проверки

`tests/unit/test_console_auth.py`, `test_console_api.py`, `test_console_overview.py`,
`test_console_sites.py`, `test_console_areas.py` (правило области и фильтр `?area=`),
общий `console_kit.py`;
`test_console_browser.py` — Chromium на 375/768/1280, включая колонки канбана, переключатель
области с запоминанием и открытие карточки с доски (job `console-e2e`,
локально `python -m playwright install chromium`; снимки — в `CONSOLE_SHOTS`).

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
