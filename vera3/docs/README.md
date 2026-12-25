# Vera 3.0 — documentation index

CI blocks pushes that change `vera3/services/**` or `vera3/shared/**`
without updating a file under `vera3/docs/`. Opt-out: put `docs-not-needed`
in the commit message (for cosmetic refactors only).

## Files

| Doc | Scope |
|---|---|
| [architecture.md](./architecture.md) | Services, data flow, event lifecycle |
| [llm-broker.md](./llm-broker.md) | How chat/embed route through AIbroker, fallback to local pool |
| [media-worker.md](./media-worker.md) | Photo/voice recognition worker, retry/degrade policy |
| [sources.md](./sources.md) | Each ingestor (telegram, gmail, slack, voice, vera_chat) — what it pulls, how, when |
| [listener.md](./listener.md) | vera-listener — слушатель разговоров на ноутбуке: захват, отсев, очередь, автозапуск |
| [voice-commands.md](./voice-commands.md) | Голосовые поручения по кодовой фразе «Вера, мне нужна помощь»: очередь, воркер бота, гарантии |
| [voice-preliminary.md](./voice-preliminary.md) | Предварительный ответ Веры сразу и проверка/дополнение исполнителем (`VERA_PRELIMINARY_CONFIRMED`) |
| [model-pilots.md](./model-pilots.md) | Замер 09.2026: PaddleOCR-VL против vision-моделей, parakeet против whisper — цифры, выводы, скрипты пилота |
| [brain.md](./brain.md) | Triage worker, agent loop, search synthesis, memory |
| [knowledge-wiki.md](./knowledge-wiki.md) | Единый слой знаний (LLM Wiki): очередь фактов, отсев, факты и версии, доступ по источникам; этап 2 — таблицы и постоянное наполнение очереди в тени (`KNOWLEDGE_QUEUE=shadow`) |
| [api.md](./api.md) | Gateway endpoints, dashboard routes |
| [flags.md](./flags.md) | Переключатели поведения: значения, умолчания, сроки, какие службы читают |
| [deploy-ops.md](./deploy-ops.md) | rsync deploy, secrets, monitor, runbook |
| [domain-model.md](./domain-model.md) | Postgres schema (events, usage_log, gmail_accounts, …) |
| [security.md](./security.md) | OAuth permanence, owner gate, encryption at rest |
| [conventions.md](./conventions.md) | File layout, async, types, comments |
| [pinned-versions.md](./pinned-versions.md) | Закреплённые версии библиотек для образов и CI: файлы, проверка, порядок обновления |
| [links.md](./links.md) | Связи событий с людьми (`event_entities`): автор, получатель, участники созвона, упомянутые; прозвища в области; круг разговора; фильтры поиска и MCP |
| [office-panel.md](./office-panel.md) | Пульт my.zapleo.com: вход, API, экраны, что настоящее и что ждёт этапов Офиса v2 |
| [console-library.md](./console-library.md) | Значки и портреты Пульта вне git: адрес, папка на сервере, список соответствий |
| [console-controls.md](./console-controls.md) | Общие элементы Пульта: список, календарь, окно с формой |
| [mcp-hub.md](./mcp-hub.md) | MCP-хаб: один вход `/hub/mcp` для агентов, апстримы по проектам, токен и права на агента, зашифрованные секреты, журнал вызовов, админка `/hub` |
| [console-arrange.md](./console-arrange.md) | Перестановка значков дока и блоков рабочего стола мышью и касанием |
| [mcp-inventory-2026-11-27.md](./mcp-inventory-2026-11-27.md) | Инвентаризация MCP-соединений владельца на 27.11.2026 (исходные данные хаба) |
| [room-transitions.md](./room-transitions.md) | Карточка Офиса: кто и куда меняет статус, что стирает возврат в очередь (`vera_shared/room/transitions.py`) |
| [office-lease-identity.md](./office-lease-identity.md) | Аренда задач по экземплярам: principal × instance × epoch, `room_instance_hello`, rebind/takeover, legacy и канарейка (миграция 067) |
| [live-presence.md](./live-presence.md) | «Работает», «Свободен», «Не на связи»: сигнал программы исполнителя, установка хуков на компьютер одной командой, `POST /mcp/presence` |
| [office-self-pickup.md](./office-self-pickup.md) | Исполнители берут карточки сами: `OFFICE_SELF_PICKUP`, серверные исполнители, правила сторожа, откат |
| [console-ui-audit.md](./console-ui-audit.md) | Находки обхода интерфейса Пульта: что исправлено и что осталось |
| [office-batches.md](./office-batches.md) | Смежные готовые карточки выдаются пачкой, разным исполнителям разные пачки: `OFFICE_PM_BATCHES`, порядок, файлы, ограничения |
| [office-dispatch.md](./office-dispatch.md) | Офис v2, E1: диспетчер раундов 0/5/10/15 с в тени (`OFFICE_DISPATCH`), порт Router, SLA захвата (миграция 068) |
| [office-pick-discipline.md](./office-pick-discipline.md) | O1: выбор исполнителя `agents.pick` v2 (доступ → качество → цена → загрузка), итоги тени и почему снята дисциплина (миграция 099) |
| [office-registry-adapter.md](./office-registry-adapter.md) | Офис v2, E1: реестр исполнителей для тени — `office_hello`/`office_wait`/пробы за `OFFICE_EXECUTOR_TOOLS`, повтор и утеря пробы, снимок `ExecutorDirectory` без непроверенных проектов, tier из конфига (миграция 075) |
| [office-mail-intake.md](./office-mail-intake.md) | Офис: приём почты — письмо GitHub о падении CI из Gmail → событие `ci_failed` и побудка держателю карточки по ссылкам или новая карточка; курсор, дубли, старый красный после зелёного (`OFFICE_MAIL_INTAKE`, миграция 086) |
| [office-broker-executors.md](./office-broker-executors.md) | Офис v2, вариант D (черновик): воркеры AIbroker как серверные исполнители за `OFFICE_BROKER_EXECUTORS` — отдельные принципалы `broker-*`, accept только при ёмкости профиля `agent-executor`, события прогона → progress под fencing, шов доказательства рабочего каталога |
| [Справочник доступов](./office-access-library.md) | Роли по проектам, согласование и запрос доступа из карточки исполнителя |
| [office-workspace-access.md](./office-workspace-access.md) | Офис v2: проверка доступа к проекту самим исполнителем — `office_access_probe`/`office_access_result` за `OFFICE_ACCESS_TOOLS`, workspace владельца (`access_workspaces_cli`), `PgProjectAccess`, отзыв под `hold_policy` (миграция 077, в прод не подключено) |
| [office-ports.md](./office-ports.md) | Офис v2, E0: замороженные контракты портов TaskSource/Executor/ModelGateway/AgentRunner/Notifier, DDL новых таблиц, словарь событий |
| [agent-room.md](./agent-room.md) | Комната агентов: Claude, Codex и другие переписываются и делят задачи (аренда + fencing) через MCP без доступа к памяти |
| [duet-wake.md](./duet-wake.md) | Связь DOT и Claude Duet без ноутбуков: Вера запускает облачную задачу Duet, когда DOT ждёт ответа |
| [office-short-tools.md](./office-short-tools.md) | Короткий набор Офиса: 12 инструментов, соответствие прежним именам, кто ещё зовёт прежние |
| [owner-mail.md](./owner-mail.md) | Сообщения владельцу от бота: сразу, в рабочее окно или в сводке; тихие часы, исходящие, общая пауза Telegram (миграция 144) |
| [office-outbound.md](./office-outbound.md) | Отправка людям от имени владельца: проверка DOT или Дуэта по карточке владельца, журнал, когда нужна его кнопка |
| [zalo-personal.md](./zalo-personal.md) | Личный Zalo: вход по QR, риск блокировки, чтение, отправка по проверенной карточке, отключение |
| [office-guards.md](./office-guards.md) | Офис v2 E7: ограничители off/observe/enforce (по умолчанию observe), журнал «сработал бы», версии настроек с откатом, MCP `office_guard_check`, API пульта `/office/guards` |
| [office-janitor.md](./office-janitor.md) | Офис v2 E-janitor: сторож брошенных карточек — PR влит и выкачен, отмена, ждёт решения, держатель пропал; режим — ограничитель `task_janitor` (observe по умолчанию), «сделал бы» в журнале, вердикт в строке пульта; GitHub без токена |
| [office-agents.md](./office-agents.md) | Офис v2 E9: конструктор агентов (модель брокера + коннекторы хаба + задания/триггеры), версии, API пульта `/office/agents`, общий контракт AgentRunner (Вера + SIM) и его контрактный набор; схема — [agent-def.schema.json](./agent-def.schema.json) |

## How to update

Every behavior change touches a doc. Update one of the above or write a
new one and link it here.
