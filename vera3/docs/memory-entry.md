# Память: один вход «запомни» и «найди» (план 6.3)

Карточка Офиса `plan63-memory-entry-server-20261223`. План 6.3 принят владельцем
23.12.2026; эта часть — память.

## «Запомни» — `vera_shared.memory.remember.remember_fact`

Единственная функция записи факта. Её зовут:

| Вход | Где | Доверие |
|---|---|---|
| `POST /v1/memory/remember` (и прежнее имя `/v1/claude/remember`) | `services/gateway/src/gateway/claude.py` | доверенный |
| MCP `remember` | `services/mcp/src/vera_mcp/write_tools.py` | доверенный |
| Агент поиска, инструмент `memory.remember` | `services/brain-search/src/brain_search/agent_tools.py` | недоверенный (`trusted=False`) |
| `agent_memory.write_agent_memory` (совместимость) | `shared/vera_shared/memory/agent_memory.py` | недоверенный |

Порядок решения:

1. **Точный повтор не пишем.** Тот же текст среди фактов памяти (`claude`,
   `vera_memory`) — возвращаем прежнюю запись (`dedup_reason: "exact"`).
   Сверяется сам текст, а не ключ строки: после обновления А → Б ключ остаётся от А,
   и повторно названный А — это изменение, а не повтор.
   Повтор скрытого своего факта (`claude`) возвращает его из скрытия, как раньше.
2. **Похожее ищем среди всех видимых фактов памяти без срока давности**
   (раньше — только `source=claude` за 7 дней). Запрос — точный перебор по
   `event_embeddings` (`ORDER BY (<=>) + 0` уводит его с общего ANN-индекса,
   который отфильтровал бы факты памяти до пустоты).
3. **Сходство ≥ 0.80** (`AMBIGUOUS_THRESHOLD`) и те же слова, отличие только в регистре и
   знаках — **обновляем текст** прежней записи (`events.edit.update_event`, вектор пишется
   сразу), `dedup_reason: "updated"`. В MCP журнал — `update_event`, `undo` вернёт прежний текст.
4. **Сходство ≥ 0.80, слова другие** — модель решает, то же ли это (`memory/judge.py`:
   `same_fact`, агент `memory-judge`). «То же» — обновляем, «другое» — добавляем новую запись.
   Одного сходства мало: «телефон Анны» и «телефон Ольги» по вектору почти совпадают.
   **Отказ модели** (нет ответа, мусор вместо `{"same": bool}`) — простая запись нового факта.
5. Иначе — новая запись. Модель не зовётся ни при точном повторе, ни при
   явном сходстве, ни без похожего.

Ключ новой строки — хэш текста. Если он занят строкой с уже поправленным текстом,
факт пишется под свободным ключом (`insert_fact_row`), а не теряется.

Каждая запись, обновление и возврат из скрытия через MCP и шлюз попадают в `mcp_audit`
в той же транзакции (`memory/journal.py`: `FactJournal`); у шлюза `client=gateway`.
Ответ отдаёт `audit_id`, `undo` откатывает запись. Скрытый факт агента помечен
`metadata.written_by`, в журнал не пишется.

Похожая запись занята воркером (`processing`) — пишем рядом новую со статусом
`superseded` и ссылкой на неё (прежнее поведение), факт не теряется.

### Недоверенный писатель

Агент поиска читает чужие письма и чаты. Его факт остаётся **скрытым до
подтверждения владельцем**, как и раньше (`vera_memory`, `hidden`,
`metadata.verified=false`, подтверждение на `/approvals`). Недоверенная запись
не обновляет видимые факты, не зовёт эмбеддинг и модель; точный повтор (даже
скрытого или отклонённого) не пишется. Видимость «личного» (только DOT и
claude-duet) этим изменением не затронута — признак «личное» делают отдельно.

### Пересказ входящих не пишем

В память попадают только факты, решения, задачи и предпочтения. Триаж и
приём событий пересказы в `claude`/`vera_memory` не пишут; прямой приём
`POST /event/claude` и `POST /event/vera_memory` шлюз отклоняет (400).

## «Найди» — `vera_shared.memory.find.find`

| Вход | Где |
|---|---|
| `POST /v1/memory/find` `{q, limit, mode}` | `services/gateway/src/gateway/claude.py` |
| MCP `find(query, limit, mode)` | `services/mcp/src/vera_mcp/read_tools.py` |

`mode=auto` (по умолчанию) выбирает путь `needs_model`:

- **простой запрос** (до 6 слов, без «почему / как / сколько / сравни / итог /
  что решили …») — обычный поиск brain-search `retrieve_only`, **без модели**;
- **сложный** — агентный цикл brain-search (`use_agent`): модель добирает
  контекст инструментами и отвечает.

`mode=search` / `mode=answer` задают путь явно. В ответе поле `mode` — какой путь
сработал.

## Модели

Цепочка Sonnet → Sol → бесплатный Gemini → платный Gemini задаётся **в Брокере**
очередью `agent.memory` (имя — настройка `MEMORY_AGENT_QUEUE`, по умолчанию
`agent.memory`). В коде Веры имён моделей нет. Без потолков: вызов не ставит
`free_only`, свой лимит ожидания или ценовой потолок. Очередь используют
`memory-judge` и агентный цикл поиска (`agent-loop`).

Пока `AGENT_QUEUES` не `on` или очереди в Брокере нет, вызовы идут прежней
capability `chat:smart` (`queue_route`, откат только на структурный отказ
Брокера) — выкладка кода безопасна и до настройки очереди.

## Места, переведённые на `remember_fact`

| Было | Стало |
|---|---|
| `brain_search/agent_tools.py::_exec_memory_remember` → `agent_memory.write_agent_memory` (своя вставка `EventRow`, без дедупа) | `remember_fact(trusted=False)` |
| `vera_shared/memory/agent_memory.py::write_agent_memory` (своя вставка) | обёртка над `remember_fact(trusted=False)` |
| `gateway/events.py` `POST /event/vera_memory`, `/event/claude` — запись факта мимо дедупа | отказ 400 со ссылкой на `/v1/memory/remember` |
| `scripts/save_facts.py` — `POST /event/vera_memory` | `POST /v1/memory/remember` |
| `gateway/claude.py`, `vera_mcp/write_tools.py::remember` | уже через `remember_fact`; новое поведение «обновить похожее» |

Тест `test_memory_entry.py::test_no_other_writer_creates_memory_rows` следит,
чтобы строки `claude`/`vera_memory` создавались только в `memory/store.py` и
`memory/remember.py`.

## Не тронуто

`room/task_lifecycle.py`, `room/intervals.py`, диспетчер, признак «личное».
Миграция не понадобилась (номер 126 не занят этой работой).

## Тесты

- `tests/unit/test_memory_entry.py` — решение «повтор / обновить / модель /
  новая», отказ модели, недоверенный писатель, выбор пути «найди», закрытые обходы.
- `tests/unit/test_claude_remember.py` — запрос похожего без срока, серая зона.
- `tests/integration/test_mcp_postgres.py` — обновление вместо `superseded`,
  факт двухмесячной давности, скрытый факт агента, `undo` обновления, возврат А → Б → А,
  занятый ключ, журнал записи через шлюз.

## Имена в коде

- `memory/store.py`: `content_hash` (ключ точного повтора), `find_exact` (поиск повтора),
  `text_of` (текст записи), `insert_fact_row` (вставка с разбором занятого ключа), `insert_hidden` (скрытая запись недоверенного факта).
- `memory/find.py`: `resolve_mode` выбирает путь для `mode=auto`.
- `gateway/claude.py`: `memory_find` с телом `FindRequest`; ответ чистит `gateway.query.redact_search`.
