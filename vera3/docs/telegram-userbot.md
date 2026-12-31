# Telegram userbot: модули приёма

Контейнер `vera3-ingestor-telegram` запускается командой
`python -m ingestor_telegram.userbot`. Код приёма разделён по обязанностям,
поведение не менялось. Живой Telegram в тестах не нужен.

| Модуль (`ingestor_telegram/`) | Обязанность | Публичные имена |
|---|---|---|
| `userbot.py` | Запуск: журнал, движок БД, сервер uvicorn, наблюдатель за аккаунтами | `main` |
| `userbot_session.py` | Настройки из окружения, чтение основной сессии из БД | `API_ID`, `API_HASH`, `PHONE`, `SPOOL_DIR`, `load_session_string` |
| `message_save.py` | Разбор одного сообщения, определение автора, запись события `source='telegram'` | `save_message`, `SessionChanged` |
| `telegram_receivers.py` | Подключение, переподключение, пульс, остановка; один клиент на аккаунт | `TelegramReceivers` |

## Правила

- Сессия Telegram открывается ровно один раз на аккаунт, в
  `TelegramReceivers.listen`.
- `save_message(client, msg, slot=None, me_id=None)` возвращает `True`, если
  появилось новое событие. Временный сбой уходит исключением, сообщение
  остаётся в очереди на диске. `SessionChanged` — аккаунт отключён или вошёл
  заново, очередь не очищается.
- Тексты сообщений, имена и телефоны в журнал не пишутся.
- Тесты подменяют имена в модуле, где они используются:
  `message_save.own_message_count`, `message_save.min_own_messages`,
  `message_save.sync_message_entities`, `message_save.private_proof`,
  `telegram_receivers.TelegramClient`, `telegram_receivers.StringSession`.
- Переходников нет: `sync_projects` берёт настройки из `userbot_session`.
- Каждый модуль не длиннее 200 строк. `save_message` перенесена целиком одной
  функцией, поэтому разбор, автор и запись живут в одном модуле.

## Чтение очереди Telegram

Инструмент Hub `telegram_scheduled` читает очередь выбранного диалога через пользовательскую сессию Telegram. Для каждого сообщения доступны ID, текст, время UTC и сведения об ответе и теме. Исчезновение ID из очереди само по себе не подтверждает доставку. Действуют обычные права Hub на чтение личного Telegram.
