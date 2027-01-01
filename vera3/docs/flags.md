# Переключатели поведения

Все переключатели описаны в `vera_shared/flags` и читаются только через этот пакет. Секреты, адреса, размеры и сроки
сюда не входят: их список лежит в `tests/unit/test_flags_registry.py` (`NOT_FLAGS`).

## Как читается значение

| Функция | Что возвращает |
|---|---|
| `flags.on(имя)` | включён или нет |
| `flags.mode(имя)` | одно из допустимых значений |
| `flags.number(имя)` | число |
| `flags.text(имя)` | строку без изменений, пустую тоже; разбирает её тот, кто читает |

- «Включено» везде одинаково: `1`, `true`, `yes`, `on`. «Выключено»: `0`, `false`, `no`, `off`. Регистр и пробелы не важны.
- Пустое значение равно умолчанию. Исключение: списки и имена (`text`), где пусто может значить «никому».
- Незнакомое значение: одна запись ERROR в журнал и умолчание. Исключение: `INBOX_STORE`, его чтение
  падает с ошибкой. Пульт при этом запускается, останавливается только разбор Входящих («отказ запуска» в таблице).
- `OFFICE_DISPATCH=new` останавливает запуск бота: живой выдачи пока нет.
- Числа автомасштаба (`OFFICE_BROKER_SCALE_MAX` и соседние) проверяет `broker_scale_settings`: с неверным числом серверные
  исполнители не стартуют.
- Службы `pult-worker` и `dashboard-reader` получают всё окружение `dashboard`: это та же программа. Отдельно в таблице они не названы.
- `PM_ENGINE` у диспетчера и пульта должен совпадать, чтобы не выдавать новые архитектурные заказы до первого прохода PM.

## Как добавить переключатель

1. Описать его (`Flag`) в файле своей области: `office.py`, `inbox.py`, `room.py`, `finance.py` или `platform.py`.
   Временному указать дату удаления `until`.
2. Передать в `infra/docker-compose.yml` каждой службе из `services`. Общие для служб Офиса лежат в `x-office-env`,
   для Входящих в `x-inbox-env`.
3. Обновить таблицу ниже: `PYTHONPATH=shared python -m vera_shared.flags.table` (функция `render`).

`tests/unit/test_flags_registry.py` проверяет, что код, compose и таблица совпадают с реестром. Если служба читает
переключатель, но намеренно его не получает, причина записывается в `gaps` и видна в таблице как «Не передан».

## Все переключатели

| Переключатель | Тип | Умолчание | Допустимо | Срок | Службы | Назначение |
|---|---|---|---|---|---|---|
| `OFFICE_ROOM` | text | `main` | текст | постоянный | dashboard, dispatcher, mcp, bot-telegram, finance, ingestor-telegram, brain-triage | Комната карточек Офиса. |
| `OFFICE_AUTO_PICKUP` | toggle | `on` | on, off | постоянный | dashboard, dispatcher, mcp, bot-telegram, finance | Новые карточки можно брать из общей очереди. |
| `OFFICE_SELF_PICKUP` | text | `muai,academy` | текст | постоянный | dashboard, dispatcher, mcp, bot-telegram, finance | Проекты через запятую, где исполнители берут карточки сами; пусто возвращает прежнюю раздачу. |
| `OFFICE_CLOUD_SLOTS` | number | `0` | число | постоянный | dashboard, dispatcher, mcp, bot-telegram, finance | Сколько карточек облако берёт первым сразу; 0 — облако только при занятых серверных, по одной. |
| `OFFICE_DISPATCH_CANARY` | text | пусто | текст | постоянный | dashboard, dispatcher, mcp, bot-telegram, finance | Проекты через запятую, где диспетчер рассылает предложения. |
| `OFFICE_EXECUTOR_TIERS` | text | пусто | текст | постоянный | dashboard, dispatcher, mcp, bot-telegram, finance | Очередность исполнителей: `имя:primary` через запятую. |
| `OFFICE_PM_BATCHES` | mode | `off` | off, shadow, on | 2027-03-31 | dashboard, dispatcher, mcp, bot-telegram, finance | Смежные готовые карточки выдаются пачкой. |
| `STALL_EXCLUDE_PROJECTS` | text | `Lamas,Sintegrum,SinHRM,ИИ-звонилка` | текст | постоянный | dashboard, dispatcher, mcp, bot-telegram, finance | Проекты, которые не считаются зависшими; пусто — считаются все. |
| `CONSOLE_WORK_PROJECTS` | text | пусто | текст | постоянный | dashboard, dispatcher, mcp, bot-telegram, finance | Рабочие проекты через запятую; пусто — список в коде. |
| `CONSOLE_WORK_HOSTS` | text | пусто | текст | постоянный | dashboard, dispatcher, mcp, bot-telegram, finance | Рабочие хосты через запятую; пусто — список в коде. |
| `PM_ENGINE` | mode | `off` | off, on, drain | 2027-03-31 | dashboard, dispatcher, mcp, bot-telegram | PM как роль движка: работает, доделывает начатое или выключен. |
| `OFFICE_DISPATCH` | mode | `old` | old, shadow, new | 2027-03-31 | bot-telegram | Диспетчер раундов; new пока останавливает запуск. |
| `OFFICE_OFFER_MISSED` | toggle | `off` | on, off | постоянный | bot-telegram | Предлагать старые карточки, которых исполнителям не предлагали. |
| `OFFICE_BROKER_PROJECT_ACCESS` | mode | `none` | none, attested | постоянный | bot-telegram | Как серверный исполнитель доказывает доступ к проекту. |
| `OFFICE_BROKER_AUTOSCALE` | mode | `off` | off, shadow, on | 2027-03-31 | bot-telegram | Число серверных исполнителей по ресурсам и лимитам. |
| `OFFICE_BROKER_SCALE_MAX` | text | `4` | текст | постоянный | bot-telegram | Потолок серверных исполнителей, целое от 1 до 10. |
| `OFFICE_BROKER_RUN_PEAK_MB` | text | пусто | текст | постоянный | bot-telegram | Оценка пика памяти одного прогона, МБ; пусто — оценка кода. |
| `OFFICE_BROKER_HOST_RESERVE_MB` | text | пусто | текст | постоянный | bot-telegram | Запас памяти сервера, МБ; пусто — запас в коде. |
| `OFFICE_BROKER_GITHUB_REPOS` | text | пусто | текст | постоянный | bot-telegram | Репозитории проектов для PR, `проект=владелец/имя`. |
| `OFFICE_NOTICE_CUTOVER_UTC` | text | пусто | текст | постоянный | mcp, bot-telegram | С какого времени бот шлёт отчёты о закрытии; пусто — не шлёт. |
| `OFFICE_NOTICE_ROOM_PERMITS` | toggle | `off` | on, off | постоянный | mcp | Разрешение на личный отчёт о закрытии из комнаты. |
| `OFFICE_OWNER_DISPATCH_CHATS` | text | пусто (compose: `-1002884053196`) | текст | постоянный | mcp, bot-telegram, ingestor-telegram | Чаты, где слова владельца принимаются как поручение. |
| `OFFICE_OWNER_VOICE_PRINCIPALS` | text | `sim` | текст | постоянный | mcp | Кто передаёт голос владельца. |
| `OFFICE_EXECUTOR_TOOLS` | text | пусто | текст | постоянный | mcp | Кому открыты инструменты исполнителя; пусто — никому. |
| `OFFICE_ACCESS_TOOLS` | text | пусто | текст | постоянный | mcp | Кому открыты инструменты проверки доступа; пусто — никому. |
| `OFFICE_FORGET_SESSIONS` | mode | `off` | off, dry_run, on | постоянный | dashboard | Удаление давно молчащих регистраций. |
| `OFFICE_DASHBOARD_FIXED_FILE_PROBE` | toggle | `off` | on, off | 2027-03-31 | dashboard | Проба передачи встроенного файла. |
| `OFFICE_DASHBOARD_FILE_UPLOADS` | toggle | `off` | on, off | постоянный |  | Загрузка своих файлов в Офис. **Не передан dashboard:** выключено намеренно, пока не все отдающие файлы службы проверяют получателя. |
| `OFFICE_ACTIVE_WINDOW_HOURS` | number | `72` | число | постоянный | dashboard | Сколько часов видна карточка проекта «только активные». |
| `OFFICE_EXCLUDE_PREFIXES` | text | `SIN-,STEP-` | текст | постоянный | dashboard | Карточки с этими префиксами не входят в отчёт Офиса. |
| `OFFICE_EXCLUDE_PROJECTS` | text | `Sintegrum,ИИ-звонилка,SIN,STEP` | текст | постоянный | dashboard | Проекты вне отчёта Офиса. |
| `OFFICE_ACTIVE_ONLY_PROJECTS` | text | `Orchestra,Lamas,SinHRM` | текст | постоянный | dashboard | Проекты, где в отчёте только активные карточки. |
| `OFFICE_JANITOR_REPOS` | text | пусто | текст | постоянный | dashboard, dispatcher, mcp, bot-telegram, finance | Репозитории, чьи PR проверяет сторож карточек; пусто — список в коде. |
| `OFFICE_MAIL_INTAKE` | mode | `off` | off, dry, on | постоянный | dashboard, dispatcher, finance | Письма GitHub о падении CI становятся событиями Офиса. |
| `OFFICE_MAIL_ACCOUNTS` | text | пусто | текст | постоянный | dashboard, dispatcher, finance | Ящики приёма почты; пусто — приём ничего не берёт. |
| `OFFICE_MAIL_REPOS` | text | пусто | текст | постоянный | dashboard, dispatcher, finance | Репозитории приёма почты; пусто — список в коде. |
| `INBOX_STORE` | mode | пусто | kv, tables, иначе отказ запуска | 2027-03-31 | dashboard, dispatcher, finance | Откуда читать разбор; пусто — таблицы. |
| `INBOX_OWNER_RULES` | text | пусто | текст | постоянный | dashboard, dispatcher, mcp, bot-telegram, finance | Правила владельца, если их нет в Пульте; пусто — правила в коде. |
| `GMAIL_MARK_READ` | mode | `off` | off, dry_run, on | постоянный | dashboard, dispatcher, finance, ingestor-gmail | Отмечать разобранные неважные письма прочитанными в Gmail. |
| `GMAIL_MARK_READ_EXACT` | text | пусто | текст | постоянный | dashboard, dispatcher, finance, ingestor-gmail | Пилот по точным парам ящик/письмо; не задан — прежний режим, пустой — никого. |
| `GMAIL_ATTACHMENT_TEXT` | toggle | `off` | on, off | постоянный | ingestor-gmail | Читать текст вложений личных ящиков. |
| `DISPATCHER_MODE` | mode | `off` | off, live | постоянный | dashboard, dispatcher | Сервер-диспетчер входящих. |
| `DISPATCHER_NAME` | mode | `Acer_Dispatcher` | Acer_Dispatcher, Server_Dispatcher | постоянный | dashboard, dispatcher, mcp, bot-telegram, finance | Имя, под которым пишет диспетчер. |
| `DISPATCHER_QUEUE` | text | `agent.office` | текст | постоянный | dispatcher | Очередь Брокера для решения. |
| `DISPATCHER_SECOND_QUEUE` | text | `agent.office.qa` | текст | постоянный | dispatcher | Очередь второго взгляда; off — без него. |
| `DISPATCHER_MIN_CONFIDENCE` | number | `0.7` | число | постоянный | dashboard, dispatcher, mcp, bot-telegram, finance | Уверенность, ниже которой нужен второй взгляд, от 0 до 1. |
| `ROOM_NAMES` | text | `main` | текст | постоянный | mcp | Комнаты, открытые токенам комнаты. |
| `ROOM_SOURCE_KINDS` | text | пусто | текст | постоянный | mcp | Род автора статических токенов, `имя:род`. |
| `ROOM_OAUTH_ENABLED` | toggle | `off` | on, off | постоянный | mcp, dashboard, bot-telegram, ingestor-telegram | Вход агентов по OAuth. |
| `ROOM_OAUTH_ACTORS` | text | `dot` | текст | постоянный | mcp | Кому владелец может выдать комнату. |
| `ROOM_OAUTH_REDIRECT_HOSTS` | text | `chatgpt.com` (compose: `chatgpt.com,claude.ai`) | текст | постоянный | mcp | Допустимые хосты возврата OAuth. |
| `MEMORY_OAUTH_ACTORS` | text | пусто | текст | постоянный | mcp | Кому владелец может выдать личную память; пусто — никому. |
| `OAUTH_PUBLIC_CLIENT_HOSTS` | text | `claude.ai,chatgpt.com` | текст | постоянный | mcp | Хосты клиентов без секрета. |
| `ROOM_RULES_REQUIRED_ACTORS` | text | пусто | текст | постоянный | mcp | Кто обязан подтвердить памятку; `*` — все. |
| `ROOM_ROOT_SEAT` | text | пусто | текст | постоянный | mcp | Входы хаба, возвращающие сессии с правами без handle: `агент:учётка:сессия` для отдельного хранителя, `агент:учётка:сессия@семейство` для штатного входа DOT и Duet; пусто — выключено. |
| `ROOM_ATTEST_ENABLED` | toggle | `off` | on, off | постоянный | mcp | Подтверждение ответа владельца по голосовой просьбе. |
| `ROOM_ATTEST_ACTORS` | text | `dot` | текст | постоянный | mcp | Кто может подтверждать ответ владельца. |
| `ROOM_METADATA_ENABLED` | toggle | `off` | on, off | постоянный | mcp | Правка ответственного и следующего шага без аренды. |
| `ROOM_LEASE_INSTANCE_REQUIRED` | text | пусто | текст | постоянный | dashboard, dispatcher, mcp, bot-telegram, finance | Кому нельзя брать карточки без instance. |
| `VOICE_HELP_ROOM` | text | `main` | текст | постоянный | dashboard, dispatcher, mcp, bot-telegram, finance | Комната карточек голосовых просьб. |
| `PULT_MCP_CLIENTS` | text | пусто | текст | постоянный | dashboard, mcp | Кому открыт Пульт через MCP; пусто — никому. |
| `MCP_EVENTS_DELIVERY` | toggle | `on` | on, off | постоянный | mcp | Доставка событий подписчикам MCP. |
| `TELEGRAM_DUET_SETUP` | toggle | `off` | on, off | постоянный | mcp | Регистрация клиента Telegram для Дуэта. |
| `FINANCE_SYNC` | mode | `inproc` | inproc, service | постоянный | dashboard, finance | Где идёт синхронизация Mono и Bybit: Пульт или vera3-finance. |
| `FINANCE_READ` | mode | `pg_fallback` | kv, shadow, pg_fallback | 2027-03-31 | dashboard | Откуда читать ручные записи. |
| `FINANCE_FEED` | toggle | `on` | on, off | постоянный | dashboard | Лента операций в Пульте. |
| `FINANCE_INBOX` | toggle | `on` | on, off | постоянный | dashboard | Операции попадают во Входящие. |
| `FINANCE_EXPLAIN` | toggle | `off` | on, off | постоянный | dashboard, finance | Объяснения операций. |
| `FINANCE_BYBIT_LEDGER` | toggle | `off` | on, off | постоянный | dashboard | История биржи Bybit в цикле Пульта. |
| `FINANCE_BYBIT_FUNDING_PAY` | toggle | `on` | on, off | постоянный | dashboard | Bybit Pay: только funding_pay в цикле Пульта. |
| `FINANCE_BYBIT_BACKFILL_DAYS` | number | `365` | число | постоянный | dashboard, finance | Глубина истории Bybit, дней. |
| `FINANCE_OBLIGATIONS_IMPORT` | mode | `dry-run` | dry-run, apply | 2027-03-31 | dashboard | Разовый перенос обязательств. |
| `VERA_FINANCE_CALENDAR_NIGHTLY` | toggle | `off` (compose: `1`) | on, off | постоянный | dashboard | Ночной пересчёт финансового календаря. |
| `FINANCIER` | toggle | `on` | on, off | постоянный | dashboard | Агент Финансист. |
| `FINANCIER_BACKLOG` | toggle | `on` | on, off | постоянный | dashboard | Финансист разбирает старые операции. |
| `FINANCIER_NIGHT_HOUR` | number | `3` | число | постоянный | dashboard | Час ночного прохода Финансиста. |
| `D3_RECEIPTS` | toggle | `off` | on, off | постоянный |  | Разрешает записать связи чеков. **Не передан скриптам:** задаётся в команде `scripts/finance_receipt_match.py`. |
| `AGENT_QUEUES` | text | `off` | текст | постоянный | gateway, mcp, brain-triage, brain-search | Очереди агентов Брокера: `on` — все, иначе имена через запятую. **Не передан dashboard:** вызовы идут по capability, названные на проде очереди она не зовёт. **Не передан dispatcher:** вызовы идут по capability, названные на проде очереди она не зовёт. **Не передан bot-telegram:** вызовы идут по capability, названные на проде очереди она не зовёт. **Не передан finance:** вызовы идут по capability, названные на проде очереди она не зовёт. **Не передан media-worker:** вызовы идут по capability, названные на проде очереди она не зовёт. |
| `MEMORY_MODELS` | toggle | `off` | on, off | постоянный | gateway, mcp, brain-search | Модели памяти. |
| `MEMORY_AGENT_QUEUE` | text | `agent.memory` | текст | постоянный | gateway, mcp, brain-search | Очередь моделей памяти. |
| `KNOWLEDGE_QUEUE` | mode | `off` | off, shadow | постоянный | brain-triage | Очередь знаний в тени. |
| `KNOWLEDGE_FACTS` | mode | `off` | off, rules, model | постоянный | brain-triage | Разбор фактов: только правила или правила и модель; нужны дата и очередь знаний. |
| `KNOWLEDGE_FACTS_SINCE` | text | пусто | текст | постоянный | brain-triage | Дата начала разбора фактов, UTC; пусто — не разбирать. |
| `TRIAGE_PAIR_ROLES_ENABLED` | toggle | `off` | on, off | постоянный | brain-triage | Роли пар по истории переписки. |
| `CONTEXT_CACHE` | toggle | `off` | on, off | постоянный | brain-search | Кэш контекста поиска. |
| `AVATAR_BACKFILL_ENABLED` | toggle | `on` | on, off | постоянный | ingestor-telegram | Докачка аватаров Telegram. |
| `PULT_LOOPS` | mode | `inproc` | inproc, service | постоянный | dashboard | Где идут фоновые циклы Пульта: в процессе экранов или в vera3-pult-worker. |
| `INSTAGRAM_DIRECT` | toggle | `off` | on, off | постоянный | dashboard | Приём личного Instagram Direct в события, раз в 10 минут. |
| `CONSOLE_STUDIO_SCHEDULER` | toggle | `off` | on, off | постоянный | dashboard | Процессы Студии по расписанию. |
| `TELEGRAM_REACT_ENABLED` | toggle | `off` | on, off | постоянный | bot-telegram, ingestor-telegram | Реакция Веры на входящие Telegram. |
| `BEER_AI_DAILY_EDITION` | toggle | `off` | on, off | постоянный | dashboard, ingestor-telegram | Ежедневный выпуск BEER AI в 11:00 ICT; включать вместе с новым расписанием. |
| `BEER_AI_STANDING_POST` | toggle | `off` | on, off | постоянный | ingestor-telegram | Выпуск BEER AI уходит в канал без кнопки владельца, один раз за выпуск. |
| `TELEGRAM_REACT_NOTIFY_PER_HOUR` | number | `60` | число | постоянный | bot-telegram | Уведомлений о входящих в час. |
| `TELEGRAM_REACT_DRAFT_PER_HOUR` | number | `20` | число | постоянный | bot-telegram | Черновиков ответа в час. |
| `TELEGRAM_REACT_MAX_AGE_MINUTES` | number | `60` | число | постоянный | bot-telegram | Сообщения старше не вызывают реакции, минут. |
| `HUB_TASK_SESSIONS` | toggle | `off` | on, off, иначе отказ запуска | постоянный | mcp-hub | Хаб выдаёт права на время аренды карточки. |
| `HUB_TASK_ASSIGNMENTS` | text | пусто | текст | постоянный | mcp-hub | Назначения инструментов по билетам сессий Хаба. |
| `HUB_CATALOG_MODE` | toggle | `off` | on, off | постоянный | mcp-hub | Хаб показывает каталог вместо всех инструментов. |
| `HUB_RESPONSE_CACHE` | toggle | `off` | on, off | постоянный | mcp-hub | Кэш ответов хаба. |
| `HUB_SOURCE_STATS` | toggle | `off` | on, off | постоянный | mcp-hub | Статистика полезности источников хаба. |
| `HUB_INTERNAL_HOSTS` | text | `mcp` | текст | постоянный | mcp-hub | Внутренние адреса, куда хабу можно ходить. |
| `HUB_OAUTH_ACTORS` | text | `claude-duet,dot,claude-cloud,codex-cloud` | текст | постоянный | mcp, mcp-hub | Кому владелец может выдать хаб. |
| `HUB_DELEGATE_CLIENTS` | text | `hub` | текст | постоянный | mcp | Клиенты, которые передают имя агента хаба. |
| `DB_STATEMENT_TIMEOUT_S` | number | `30` | число | постоянный | gateway, mcp, mcp-hub, brain-triage, brain-search, bot-telegram, ingestor-gmail, ingestor-telegram, ingestor-slack, media-worker, dashboard, dispatcher, finance | Срок запроса к Postgres, секунд; 0 — без срока. |
| `DB_LOCK_TIMEOUT_S` | number | `10` | число | постоянный | gateway, mcp, mcp-hub, brain-triage, brain-search, bot-telegram, ingestor-gmail, ingestor-telegram, ingestor-slack, media-worker, dashboard, dispatcher, finance | Срок ожидания замка Postgres, секунд; 0 — без срока. |
| `DB_IDLE_IN_TRANSACTION_TIMEOUT_S` | number | `60` | число | постоянный | gateway, mcp, mcp-hub, brain-triage, brain-search, bot-telegram, ingestor-gmail, ingestor-telegram, ingestor-slack, media-worker, dashboard, dispatcher, finance | Срок открытой транзакции без запросов, секунд; 0 — без срока. |
