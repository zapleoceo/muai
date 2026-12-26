# Голосовой цикл бота: части

С 26.12.2026 (пульт, этап 8) прежний `bot_telegram/voice_worker.py` (333 строки) разделён на
модули по обязанностям. Поведение не менялось: порядок обработки, повторы, сроки, блокировки,
ответы владельцу и тексты журнала прежние. Голосовое не теряется и не обрабатывается дважды.
Правила очереди и тексты описаны в [voice-commands.md](./voice-commands.md), предварительный
ответ — в [voice-preliminary.md](./voice-preliminary.md).

| Модуль | Назначение | Внешние имена |
|---|---|---|
| `bot_telegram/voice_worker.py` | цикл в процессе бота: раз в минуту `revive_stale`, затем `notify_failed`, `track_help`, `deliver_notices` и один шаг очереди; пауза `POLL_S`, если очередь пуста | `run_forever`, `POLL_S`, `REVIVE_EVERY_S` |
| `bot_telegram/voice_step.py` | один шаг очереди: взять команду, отказать по сроку (`MAX_AGE`), разобрать обрывок в фоне, удержать просьбу о помощи или ответить из памяти | `process_one`, `HELP_TO_OPEN`, `MAX_AGE` |
| `bot_telegram/voice_open.py` | открытие срочной задачи в комнате и предварительный ответ Веры | `open_and_notify` |
| `bot_telegram/voice_failures.py` | одно честное сообщение о поручении, выполнить которое не вышло | `notify_failed` |
| `bot_telegram/voice_texts.py` | тексты владельцу | `stale_text`, `say`, `ack_text`, `failed_text`, `NOT_DONE_TEXT`, `REPROMPT_TEXT` |

Зависимости идут в одну сторону: `voice_worker` → `voice_step`, `voice_failures`;
`voice_step` → `voice_open`, `voice_texts`; `voice_failures` → `voice_texts`. Круговых
импортов и переходников нет: `voice_worker` держит только то, что зовёт сам цикл.

Состояние одно: место фонового разбора обрывков (`resolving`) создаёт `run_forever` и передаёт в
`process_one`, других общих данных у частей нет.

Журнал всех частей пишет под прежним именем `bot_telegram.voice_worker`, поэтому фильтры и
поиск по журналу не меняются. Текст речи в журнал не пишется.

## Подмены в тестах

Подмена ставится в модуль, где имя вызывается:

- `ask_brain`, `save_event`, `claim_command`, `hold_command`, `utc_naive_now`, `open_and_notify`
  для шага — в `voice_step`;
- `open_help_task`, `mark_opened` — в `voice_open`;
- `get_command` для сообщений о неудаче — в `voice_failures`;
- `revive_stale`, `notify_failed`, `track_help`, `deliver_notices`, `process_one`, `POLL_S` для
  цикла — в `voice_worker`.

Состав модулей, параметры внешних функций, длину модулей (не больше 200 строк), имя журнала и
попадание модулей в образ сервиса проверяет `tests/unit/test_voice_worker_split.py`. Образ
`bot-telegram` копирует весь `src/`, поэтому новые модули попадают в него без правок Dockerfile.
