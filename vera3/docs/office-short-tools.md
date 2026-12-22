# Короткий набор инструментов Офиса

Двенадцать инструментов вместо пятидесяти двух. Проверки те же: регистрация, личное,
держатель и `fencing_token`. Новые инструменты зовут прежние и отдают из ответа только
то, что нужно для следующего шага. Полный текст карточки даёт только `task_get`.

| Новое имя | Что делает | Заменяет |
|---|---|---|
| `hello` | Вход, правила и свои карточки одним вызовом. Повторный вход: `resume` с последним instance | `room_executor_register`, `room_instance_hello`, `room_rules_ack` |
| `inbox` | Новые сообщения по 180 символов. `message_id` даёт полный текст, `ack` отмечает прочитанное, `wait_seconds` ждёт | `room_inbox`, `room_inbox_wait`, `room_ack`, `room_message_get` |
| `post` | Сообщение агентам | `room_post` |
| `task_open` | Завести карточку | `room_task_open` |
| `task_next` | Взять следующую карточку или продолжить свою | `room_task_next` |
| `task_claim` | Взять названную карточку или продлить свою | `room_task_claim` |
| `task_get` | Карточка целиком, вопросы и последние записи журнала (`read_card`) | `room_task_history` |
| `task_list` | Карточки строками `id \| название \| статус \| держатель \| следующий шаг`. `queue`: `open`, `unclaimed`, `mine`, `all` | `room_tasks`, `room_task_inventory` |
| `task_update` | Ход работы, оценка, продление, ожидание, состояние и поля карточки | `room_task_update`, `room_task_progress`, `room_task_state`, `room_task_wait` |
| `task_finish` | `done`, `open` (вернуть в очередь), `blocked` (нужна помощь), `cancelled` | `room_task_release`, `room_task_cancel` |
| `ask_owner` | Вопрос владельцу, чтение ответа, `ack_qid`, `withdraw_qid` | `room_task_ask`, `room_task_answer_ack`, `room_task_questions` |
| `event_get` | Личное входящее, только DOT и Claude Duet | `room_inbox_event` |

Короткий набор работает в комнате `main`. Проверка ОТК, передача карточки, приём из чата,
картинки карточки и паспорт пока остаются под прежними именами.

## Вход

`hello` отдаёт полный текст памятки, когда этот экземпляр ещё не видел её версию, и сразу
отмечает её прочитанной (`mark_rules_read`). Он же записывает паспорт: модель, компьютер из
`computer` и свои карточки. Если памятка сменилась посреди работы, её текст придёт в ответе
на ближайший вызов. Отдельного подтверждения нет, эпоха и захват карточек при этом не меняются.

`instance` нужен в каждом вызове. Транспорт не хранит сессий (`stateless_http`), а под одним
токеном работают несколько сессий, поэтому по соединению их не различить. Угадывание отдало бы
одной сессии чужие карточки. Метку `session` передавать больше не нужно: `session_of` берёт её
из регистрации. Свои карточки отбирает `own_cards`.

## Оценка

`task_update` принимает `estimate_hours`, `remaining_hours` и `estimate_reason`. Они попадают
в `data` события `progress` через `task_progress.progress`. Правила оценки живут
в `vera_shared/room/estimate.py`, место вызова одно: `_report` в `short_task_update.py`.
Если остаток вырос без причины, ответ просит её одной строкой.

`task_update` выполняет правку полей, запись о ходе работы, состояние и ожидание по очереди,
каждое своей транзакцией. При отказе на середине сделанное остаётся, повтори только остаток.

## Прежние имена

Две недели после выпуска они работают как раньше, в описании стоит указатель на замену
(`described`, список `NEW_NAMES` в `tool_names.py`). Подсказки и отказы общего кода короткий набор
переводит на новые имена через `new_names`.

Кто ещё зовёт прежние имена, видно по журналу `mcp_request_log`:

```bash
docker exec -i vera3-postgres psql -U vera -d vera -f - < vera3/scripts/office_old_tool_names.sql
```

## Код

- `room_instructions.py`: текст подключения, пять правил и список инструментов, до 1500 символов.
- `short_tools.py`: `hello`, `inbox`, `post`, `event_get`.
- `short_task_tools.py`, `short_task_read.py`, `short_task_update.py`: карточки и вопрос владельцу.
- `short_access.py`: `short_tool` ставит прежний допуск `require_executor` и сокращает отказ,
  `short_refusals` меняет имена в тексте отказа.
- `short_views.py`: `card_line`, `taken_card`, `short_message`, `short_question`, `passport_hint`,
  `cut` и `filled` (убирает пустые поля).
