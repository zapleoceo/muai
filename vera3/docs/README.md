# Vera 3.0 — documentation index

[Полный текст и восстановление приёма](memory-intake-recovery.md).

Документы здесь описывают **текущее** устройство. Разборы прошлых сбоев и
замеры на дату — в [хронике](#хроника-history) (`history/`, дата в имени файла).
Каждый файл `vera3/docs` назван в этом оглавлении: это проверяет
`vera3/tests/unit/test_docs_index.py`.

[Проверка ссылок torrent и передача PM](torrent-download-reference-verification.md).

## Docs gate

`vera3/scripts/ci_gate_docs.sh` (job `docs` и `scripts/preflight.sh`) не
пропускает правку `vera3/services/` или `vera3/shared/` без правки `vera3/docs/`.
Сверх того три вещи, которые без доки не найти, должны быть в ней названы:

| Что добавлено | Как гейт это видит | Где описать |
|---|---|---|
| инструмент MCP | новая функция в `services/mcp/src/vera_mcp/*tools*.py` или `services/mcp-hub/src/vera_hub/*tools*.py` | документ службы: `mcp-claude.md`, `agent-room.md`, `mcp-hub.md`, `office-short-tools.md` |
| переменная окружения | новое имя в `os.environ`/`os.getenv`/`flags.on`/`flags.mode` или в `environment:` compose | `flags.md` или документ службы |
| таблица | `CREATE TABLE` в новой миграции или новый `__tablename__` | `domain-model.md` или документ службы |

Имя считается описанным, если оно есть словом в любом файле `vera3/docs`.
Отказ от проверки — `docs-not-needed` в сообщении коммита (только для
косметических правок). Перечисление внутренних имён функций и классов не является гейтом. Документируйте изменение поведения, публичного контракта и эксплуатации.

## Устройство и службы

| Doc | Scope |
|---|---|
| [architecture.md](./architecture.md) | Services, containers, ingest paths, `triage_status` lifecycle |
| [sources.md](./sources.md) | Each source (telegram, gmail, slack, whatsapp, zalo, voice, vera_chat…) — container, path into `events`, what it pulls |
| [domain-model.md](./domain-model.md) | Postgres schema (events, usage_log, gmail_accounts, …) |
| [api.md](./api.md) | Gateway endpoints, dashboard routes |
| [flags.md](./flags.md) | Переключатели поведения: значения, умолчания, сроки, какие службы читают |
| [conventions.md](./conventions.md) | File layout, async, types, comments, tests, risk levels |
| [security.md](./security.md) | OAuth permanence, owner gate, encryption at rest |
| [Threads — личный профиль](./threads.md) | Официальный коннектор Threads: вход, инструменты, продление и отзыв |
| [deploy-ops.md](./deploy-ops.md) | Выкладка, откат, миграции, монитор, бэкапы, runbook |
| [deploy-ops-memory.md](./deploy-ops-memory.md) | Потолки памяти контейнеров — замеры |
| [pinned-versions.md](./pinned-versions.md) | Закреплённые версии библиотек для образов и CI |
| [monitor-notifications.md](./monitor-notifications.md) | Уведомления монитора: кому, пауза, один инцидент |
| [llm-broker.md](./llm-broker.md) | Chat/embed через AIbroker |
| [llm-broker-client.md](./llm-broker-client.md) | Клиент Брокера по модулям: что где лежит и куда ставить подмены в тестах |
| [brain.md](./brain.md) | Triage worker, agent loop, search synthesis, memory |
| [media-worker.md](./media-worker.md) | Распознавание фото/голоса, повторы и деградация |
| [media-requeue.md](./media-requeue.md) | Уход за очередью медиа: какой шаг в каком модуле |
| [knowledge-wiki.md](./knowledge-wiki.md) | Единый слой знаний и сквозная очередь фактов |
| [memory-entry.md](./memory-entry.md) | Память: один вход «запомни» и «найди» |
| [links.md](./links.md) | Связи событий с людьми (`event_entities`) |
| [identity.md](./identity.md) | Один человек сквозь каналы |
| [graph-dedup.md](./graph-dedup.md) | Слияние дублей сущностей, извлечение связей |
| [graph-agent-templates.md](./graph-agent-templates.md) | Инструкции агентов графа |
| [family-register.md](./family-register.md) | Семейное дерево |
| [device-locations.md](./device-locations.md) | Локации устройств владельца |
| [agent-def.schema.json](./agent-def.schema.json) | JSON-схема описания агента (см. `office-agents.md`) |

## Источники и каналы

| Doc | Scope |
|---|---|
| [listener.md](./listener.md) | vera-listener — слушатель разговоров на ноутбуке |
| [listener-tinyasr-acer.md](./listener-tinyasr-acer.md) | TinyASR на Acer: установка, проверка и возврат Listener |
| [listener-devices.md](./listener-devices.md) | Устройства Listener в пульте |
| [voice-commands.md](./voice-commands.md) | Голосовые поручения «Вера, мне нужна помощь» |
| [voice-preliminary.md](./voice-preliminary.md) | Предварительный ответ Веры и проверка исполнителем |
| [voice-result-repair.md](./voice-result-repair.md) | Кто владеет результатом голосового поручения и доставкой |
| [voice-worker-modules.md](./voice-worker-modules.md) | Голосовой цикл бота: модули и где подменять в тестах |
| [gmail-poller.md](./gmail-poller.md) | Приём почты Gmail: модули поллера и их обязанности |
| [claude-ingestor.md](./claude-ingestor.md) | Рабочие сессии Claude Code в мозг |
| [telegram-chat-ids.md](./telegram-chat-ids.md) | Telegram: единые ключи диалогов |
| [telegram-react.md](./telegram-react.md) | Реакция Веры на новые сообщения Telegram |
| [telegram-userbot.md](./telegram-userbot.md) | Приём Telegram: модули userbot и их обязанности |
| [telegram-duet.md](./telegram-duet.md) | Telegram в Claude Duet |
| [telegram-duet-modules.md](./telegram-duet-modules.md) | Модули входа агентов в Telegram-диалоги в ингесторе |
| [bot-message-style.md](./bot-message-style.md) | Вид сообщений бота Веры |
| [Адвокат: исходящие сообщения простым языком](./outgoing-editor.md) | Аудитория, канал, оформление, согласование и текст вопроса владельцу |
| [zalo-personal.md](./zalo-personal.md) | Личный Zalo: вход по QR, риск, отправка, отключение |
| [event-money.md](./event-money.md) | Денежные факты событий и текст вложений |

## Входящие владельца

| Doc | Scope |
|---|---|
| [owner-inbox.md](./owner-inbox.md) | Входящие владельца, WhatsApp |
| [inbox-server.md](./inbox-server.md) | Серверный разбор личных входящих |
| [inbox-store.md](./inbox-store.md) | Хранилище Входящих (`inbox_items`) |
| [inbox-screen.md](./inbox-screen.md) | Экран «Входящие» |
| [inbox-related-review.md](./inbox-related-review.md) | Повторный разбор похожих вопросов |
| [golden-inbox.md](./golden-inbox.md) | Эталонный набор входящих |
| [owner-actions.md](./owner-actions.md) | Журнал действий владельца (`owner_actions`) |

## Финансы

| Doc | Scope |
|---|---|
| [finance-overview.md](./finance-overview.md) | Источники, история, безопасная автоматизация |
| [finance-store.md](./finance-store.md) | Хранилище Финансов (`fin_*`), служба синхронизации |
| [finance-poster-1259-verification.md](./finance-poster-1259-verification.md) | Проверка синхронизации и принадлежности операций Poster |
| [finance-receipts.md](./finance-receipts.md) | Чеки и операции |
| [finance-explain.md](./finance-explain.md) | Понимание транзакций |
| [finance-fx.md](./finance-fx.md) | Курсы валют (`fx_rates`) |
| [finance-obligations.md](./finance-obligations.md) | Обязательства и план платежей |
| [finance-calendar-status.md](./finance-calendar-status.md) | Статус обновления календаря |
| [financier.md](./financier.md) | Агент «Финансист» |
| [financier-modules.md](./financier-modules.md) | Финансист: модули предложений и разбора одной операции |
| [console-finance.md](./console-finance.md) | Личные финансы владельца в Пульте |

## MCP и агенты

| Doc | Scope |
|---|---|
| [mcp-claude.md](./mcp-claude.md) | Remote MCP: агенты ↔ мозг Веры |
| [mcp-hub.md](./mcp-hub.md) | MCP-хаб: один вход `/hub/mcp`, токены и права, журнал |
| [server-hub.md](./server-hub.md) | Доступ агентов-разработчиков к серверу через хаб: `vera/server`, роль `@developer`, новый исполнитель |
| [Обнаружение новых инструментов Hub](./mcp-hub-catalog-discovery.md) | Обновление каталога в ChatGPT, диагностика и приёмка в DOT |
| [mcp-events.md](./mcp-events.md) | MCP Events комнаты агентов |
| [agent-room.md](./agent-room.md) | Комната агентов: переписка и задачи (аренда + fencing) |
| [room-task-lifecycle.md](./room-task-lifecycle.md) | Жизненный цикл карточки Комнаты по модулям: взятие, правка, освобождение |
| [agent-runtime.md](./agent-runtime.md) | Логика серверных агентов (`vera_shared/agent_runtime`) |
| [agent-connectors.md](./agent-connectors.md) | Доступы агентов к коннекторам |
| [Должности в доступах к коннекторам](./connector-agent-roles.md) | Группировка вызовов, активные профили и приёмка выпуска |
| [agent-connector-tools.md](./agent-connector-tools.md) | Исполнение инструментов агентов через Хаб |
| [agent-usage.md](./agent-usage.md) | Расходы агентов |
| [agent-billing-evidence.md](./agent-billing-evidence.md) | Квитанции расходов агентов |
| [agent-dashboard-performance.md](./agent-dashboard-performance.md) | Чтение карты и расходов агентов |
| [sniffer-connectors.md](./sniffer-connectors.md) | Доступ Sniffer к коннекторам Пульта |
| [pult-mcp.md](./pult-mcp.md) | Пульт через личный MCP Веры |
| [Studio root keeper onboarding](./studio-root-keeper-onboarding.md) | Existing DOT and Duet Hub connections, Studio configuration and live acceptance |
| [duet-wake.md](./duet-wake.md) | Связь DOT и Claude Duet без ноутбуков |
| [live-presence.md](./live-presence.md) | Живой статус исполнителей, `POST /mcp/presence` |
| [coordination-protocol.md](./coordination-protocol.md) | Общая работа dot, Vera и Claude: ответственный, ссылки, отчёт |
| [delegated-attestation-operations.md](./delegated-attestation-operations.md) | Delegated attestation: operational review package |
| [ai-department.md](./ai-department.md) | ИИ-департамент в пульте |
| [beer-ai-acceptance.md](./beer-ai-acceptance.md) | Приёмка еженедельного выпуска BEER AI |
| [research/beer-ai-matrofailo/README.md](./research/beer-ai-matrofailo/README.md) | BEER AI: статус исследования стиля и оставшаяся приёмка |
| [research/beer-ai-matrofailo/corpus.psv](./research/beer-ai-matrofailo/corpus.psv) | Метаданные 191 публикации, предварительная классификация |
| [research/beer-ai-matrofailo/evidence.md](./research/beer-ai-matrofailo/evidence.md) | Проверки, версии и передача PM по исследованию BEER AI |
| [research/beer-ai-matrofailo/manual-review.md](./research/beer-ai-matrofailo/manual-review.md) | Ручные решения по доступным текстам и границы отбора |
| [research/beer-ai-matrofailo/metrics.md](./research/beer-ai-matrofailo/metrics.md) | Суммарные метрики 47 кандидатов и отдельное окно 24h |
| [research/beer-ai-matrofailo/pilot.csv](./research/beer-ai-matrofailo/pilot.csv) | Исторический пилот из шести публикаций |
| [research/beer-ai-matrofailo/training-draft.md](./research/beer-ai-matrofailo/training-draft.md) | Восемь учебных пар, дополнение для сверки с v8 |
| [office-automation.md](./office-automation.md) | Центр автоматизации: расписания и события агентов |
| [nightly-analyst.md](./nightly-analyst.md) | Ночной анализ замечаний |
| [prompt-feedback.md](./prompt-feedback.md) | Ответы владельца для ночного обзора |
| [prompt-proposals.md](./prompt-proposals.md) | Согласование правок инструкций |
| [Обзор архитектуры](./evidence/muai-six-hour-architect-review-agent-20261230.md) | Проверки обзора и согласования в Telegram |
| [stepan-public-demo.md](./stepan-public-demo.md) | Публичный чат Stepan, изоляция и подключение |
| [vera-studio.md](./vera-studio.md) | Студия Веры в пульте (бэкенд) |
| [Устойчивость расписания Студии](./evidence/studio-scheduler-no-manual-stops-20261230.md) | Проверки восстановления отправки и продолжения процессов без пересохранения |

## Брокер

| Doc | Scope |
|---|---|
| [broker-overview.md](./broker-overview.md) | Брокер → Обзор |
| [broker-console.md](./broker-console.md) | Операционные разделы Брокера |
| [broker-models.md](./broker-models.md) | «Мои модели»: подключение моделей из пульта |
| [broker-queues.md](./broker-queues.md) | Цепочки: конструктор в пульте |
| [broker-agent-registry.md](./broker-agent-registry.md) | Сотрудники Веры и их инструменты |

## Офис

| Doc | Scope |
|---|---|
| [office-ports.md](./office-ports.md) | Замороженные контракты портов, DDL, словарь событий |
| [office-intake.md](./office-intake.md) | Приём задач от внешнего источника |
| [office-mail-intake.md](./office-mail-intake.md) | Письмо GitHub о падении CI → событие и побудка |
| [office-dispatch.md](./office-dispatch.md) | Диспетчер раундов 0/5/10/15 с, тень, SLA |
| [server-dispatcher.md](./server-dispatcher.md) | Сервер-диспетчер (служба `vera3-dispatcher`) |
| [office-pick-discipline.md](./office-pick-discipline.md) | Выбор исполнителя `agents.pick` v2 |
| [office-registry-adapter.md](./office-registry-adapter.md) | Реестр исполнителей для тени |
| [office-registry-sol-b.md](./office-registry-sol-b.md) | Executor readiness: first slice |
| [office-routing-sol-a.md](./office-routing-sol-a.md) | Routing and triage: first slice |
| [room-transitions.md](./room-transitions.md) | Карточка Офиса: кто и куда меняет статус, что стирает возврат в очередь (`vera_shared/room/transitions.py`) |
| [office-lease-identity.md](./office-lease-identity.md) | Аренда по экземплярам: principal × instance × epoch |
| [room-task-queue.md](./room-task-queue.md) | Очередь карточек комнаты: модули подбора, допуска, адресности и списков (`vera_shared/room/task_queue.py` и `queue_*.py`) |
| [office-self-pickup.md](./office-self-pickup.md) | Исполнители берут карточки сами |
| [office-cloud-pickup.md](./office-cloud-pickup.md) | Облачный запуск, когда карточку на сервере взять некому |
| [cloud-environment.md](./cloud-environment.md) | Облачная среда для любого агента: установка, правила, поставщики |
| [cloud-task-prompt.md](./cloud-task-prompt.md) | Текст задания облачной сессии |
| [office-reliable-pickup.md](./office-reliable-pickup.md) | Возврат в очередь и приём задачи |
| [office-batches.md](./office-batches.md) | Смежные карточки берутся пачкой |
| [office-broker-executors.md](./office-broker-executors.md) | Исполнители брокера на сервере (вариант D) |
| [server-developers.md](./server-developers.md) | Настройки серверных разработчиков в Студии |
| [office-workspace-access.md](./office-workspace-access.md) | Проверка доступа к проекту самим исполнителем |
| [office-access-library.md](./office-access-library.md) | Справочник доступов: роли по проектам, запрос доступа |
| [pm-project-access.md](./pm-project-access.md) | Допуск проекта при приёме задач |
| [office-machine-leads.md](./office-machine-leads.md) | Дежурный каждого компьютера, обзор его сессий, выдача при молчании |
| [office-personal-contour.md](./office-personal-contour.md) | Кто берёт личные карточки и когда владелец узнаёт, что их никто не взял |
| [pm-presence.md](./pm-presence.md) | Связь с исполнителями и возврат работы PM |
| [office-pm-first-pass.md](./office-pm-first-pass.md) | Первый разбор разработки, подготовка ТЗ и повторная выдача |
| [office-pm-blocks.md](./office-pm-blocks.md) | Как PM снимает блокировки по правилам |
| [office-pm-quick-intake.md](./office-pm-quick-intake.md) | Первый проход PM по новым поручениям Room |
| [office-pm-recovery.md](./office-pm-recovery.md) | Восстановление подготовки ТЗ PM |
| [office-text-lengths.md](./office-text-lengths.md) | Длинный текст в карточках, сообщениях и формах Офиса: единая техническая граница |
| [office-pm-model-selection.md](./office-pm-model-selection.md) | Выбор модели и допуск исполнителя PM |
| [pm-release-fairness.md](./pm-release-fairness.md) | Очерёдность проверки PR в ожидании выпуска |
| [tasks/office-pm-completion-agents-tokens-20261228.md](./tasks/office-pm-completion-agents-tokens-20261228.md) | Проверка результата и следующего действия в Офисе |
| [tasks/muai-pm-full-task-pipeline-audit-fix-20261230.md](./tasks/muai-pm-full-task-pipeline-audit-fix-20261230.md) | Аудит маршрутов PM от приёма до закрытия |
| [office-qa.md](./office-qa.md) | ОТК разработки: отключён, сдача PR идёт сразу в выпуск |
| [ci-incident-routing.md](./ci-incident-routing.md) | Когда сбой GitHub Actions становится задачей Офиса |
| [evidence/ci-flaky-tests-20261229.md](./evidence/ci-flaky-tests-20261229.md) | Нестабильные тесты CI, 29.12.2026: разбор |
| [office-auto-release.md](./office-auto-release.md) | Выпуск по зелёному CI без выпускающего: слияние, выкладка, отмена упавшего, закрытие карточки |
| [office-github-board.md](./office-github-board.md) | Состояние PR, CI и выпуска в карточке |
| [office-guards.md](./office-guards.md) | Ограничители off/observe/enforce |
| [office-janitor.md](./office-janitor.md) | Сторож брошенных карточек |
| [watchdog-blocked.md](./watchdog-blocked.md) | Диспетчер заблокированных карточек |
| [watchdog-silence.md](./watchdog-silence.md) | Если исполнитель замолчал |
| [stall-board.md](./stall-board.md) | Пульт зависших задач |
| [office-agents.md](./office-agents.md) | Конструктор агентов и AgentRunner |
| [office-short-tools.md](./office-short-tools.md) | Короткий набор инструментов Офиса |
| [owner-mail.md](./owner-mail.md) | Сообщения владельцу от бота: личное сразу в любой час, сводки по расписанию; исходящие, общая пауза Telegram (миграция 144) |
| [office-outbound.md](./office-outbound.md) | Отправка людям от имени владельца |
| [office-outbound-modules.md](./office-outbound-modules.md) | Отправка от имени владельца: модули кода и их назначение |
| [office-telegram-answers.md](./office-telegram-answers.md) | Вопросы Офиса в Telegram |
| [office-closure-notices.md](./office-closure-notices.md) | Отчёты о закрытии карточек |
| [office-images.md](./office-images.md) | Передача изображений в карточках |
| [office-developer-visit.md](./office-developer-visit.md) | Визит разработчика в Офис |
| [office-hourly.md](./office-hourly.md) | Часовой отчёт |
| [office-journal.md](./office-journal.md) | Журнал работы Офиса |
| [office-wait-reason.md](./office-wait-reason.md) | Причина ожидания на карточке |
| [console-board-cards.md](./console-board-cards.md) | Карточка на доске и связки карточек |
| [office-kanban.md](./office-kanban.md) | Доска Офиса |
| [office-telemetry.md](./office-telemetry.md) | Дашборд Офиса по фактам |
| [task-effort.md](./task-effort.md) | Исполнители, время и токены в карточке |
| [employee-tasks.md](./employee-tasks.md) | Поручение сотруднику |
| [room-stage0.md](./room-stage0.md) | Комната: компактное чтение и доставка |
| [room-task-changes.md](./room-task-changes.md) | Изменения карточек комнаты |
| [room-task-inventory.md](./room-task-inventory.md) | Полная опись задач комнаты |
| [agents-now.md](./agents-now.md) | Кого ждёт карточка, этапы карточек, выданных вместе |

## Пульт

| Doc | Scope |
|---|---|
| [office-panel.md](./office-panel.md) | Пульт my.zapleo.com: вход, API, экраны |
| [pult-worker.md](./pult-worker.md) | Фоновые циклы Пульта: список, отдельная служба, один владелец |
| [pult-reader.md](./pult-reader.md) | Чтения стола в отдельном процессе: адреса, маршрут, откат |
| [console-desktop.md](./console-desktop.md) | Рабочий стол владельца: окна, раскладка, стек, разделы и обновление |
| [pult-attention-counter.md](./pult-attention-counter.md) | Счётчики вопросов и блокировок в меню Пульта |
| [console-dashboard.md](./console-dashboard.md) | Дашборд пульта |
| [console-activity.md](./console-activity.md) | Лента Офиса на рабочем столе |
| [desktop-timeline.md](./desktop-timeline.md) | События сессий за час |
| [console-arrange.md](./console-arrange.md) | Перестановка значков дока и блоков |
| [console-controls.md](./console-controls.md) | Общие элементы: список, календарь, окно с формой |
| [console-library.md](./console-library.md) | Значки и портреты Пульта вне git |
| [console-style-tokens.md](./console-style-tokens.md) | Переменные стиля |
| [console-glass.md](./console-glass.md) | Оформление Пульта |
| [console-surface.md](./console-surface.md) | Оформление рабочего стола и навигации |
| [console-live-store.md](./console-live-store.md) | Живое обновление: хранилище, темы, точечная правка |
| [console-typed-text.md](./console-typed-text.md) | Набранный, но не отправленный текст при обновлении экрана |
| [console-list-performance.md](./console-list-performance.md) | Стоимость чтения списков |
| [console-broker-requests.md](./console-broker-requests.md) | Экран «Запросы» Брокера: что и когда читается, из каких модулей состоит |
| [console-route-map.md](./console-route-map.md) | Справка → Маршруты Пульта |
| [console-inspector.md](./console-inspector.md) | Подробности в Пульте |
| [console-task-card-modules.md](./console-task-card-modules.md) | Экран карточки задачи по модулям |
| [console-projects.md](./console-projects.md) | Проекты в Офисе |
| [console-project-filters.md](./console-project-filters.md) | Фильтры во Входящих и на доске задач |
| [console-inbox-view.md](./console-inbox-view.md) | Экран «Входящие»: из каких модулей он собран |
| [console-task-source.md](./console-task-source.md) | Источник задачи в Пульте |
| [console-closure-counts.md](./console-closure-counts.md) | Счётчики закрытий |
| [console-agents-screen.md](./console-agents-screen.md) | Экран «Агенты» и карточка Сервер-диспетчера |
| [console-agents-orbit.md](./console-agents-orbit.md) | Карта связей |
| [console-agent-connectors.md](./console-agent-connectors.md) | Коннекторы в паспорте агента |
| [console-connector-reads.md](./console-connector-reads.md) | Как сотрудник читает подключённый источник |
| [console-employee-map.md](./console-employee-map.md) | Сотрудники на карте Офиса |
| [console-virtual-office.md](./console-virtual-office.md) | Виртуальный офис Пульта |
| [office-live-route.md](./office-live-route.md) | Маршруты карточек на рабочем столе и карте связей агентов |
| [console-vera-section.md](./console-vera-section.md) | Раздел «Вера» пульта |
| [console-prompt-catalog.md](./console-prompt-catalog.md) | Каталог редактируемых инструкций |
| [console-prompt-nightly.md](./console-prompt-nightly.md) | Ночной разбор правок владельца |
| [console-prompt-proposals.md](./console-prompt-proposals.md) | Предложения правил |
| [console-ui-audit.md](./console-ui-audit.md) | Находки обхода интерфейса: что исправлено и что осталось |

## Планы

| Doc | Scope |
|---|---|
| [pult-style-plan.md](./pult-style-plan.md) | План: единый стиль и экран работы агентов |
| [room-oauth-connection-plan.md](./room-oauth-connection-plan.md) | План: подключение облачного MCP комнаты |

## Хроника (`history/`)

Что случилось, замеры и пилоты на дату. Текущих правил здесь нет: они в
документах выше, со ссылкой сюда.

| Doc | Scope |
|---|---|
| [history/2026-09-04-usage-log-cron-missing.md](./history/2026-09-04-usage-log-cron-missing.md) | Ретенция `usage_log` была написана, но не запланирована |
| [history/2026-09-04-vera-backfill-dead-unit.md](./history/2026-09-04-vera-backfill-dead-unit.md) | Мёртвый юнит `vera-backfill.service` |
| [history/2026-09-13-migrations-drift.md](./history/2026-09-13-migrations-drift.md) | Учёт миграций разошёлся с базой; 034 под чужим именем |
| [model-pilots.md](./model-pilots.md) | Пилоты моделей распознавания, сентябрь 2026 |
| [mcp-inventory-2026-11-27.md](./mcp-inventory-2026-11-27.md) | Инвентаризация MCP-соединений на 27.11.2026 |
| [tasks/coordination-protocol-20261029.md](./tasks/coordination-protocol-20261029.md) | Протокол dot–Vera–Claude, 29.10.2026 |
| [pult-ci-live-benchmark.md](./pult-ci-live-benchmark.md) | Пульт: CI/CD и живые экраны — сверка с кодом и замеры |

## How to update

Поведение изменилось — поправьте документ, который его описывает, и не
дописывайте историю в текущий текст: разбор сбоя кладите в
`history/ГГГГ-ММ-ДД-<тема>.md` и добавьте строку в «Хронику». Новый файл
добавьте в оглавление, иначе упадёт `test_docs_index.py`.

- [Доставка официальных torrent в Download Station](nas-delivery.md)
- [Instagram: вход владельца, инструменты и приёмка](instagram.md)
