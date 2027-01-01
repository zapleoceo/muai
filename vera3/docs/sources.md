# Sources (ingestors)

Every source writes to the same `events` table. Telegram, Gmail, Slack,
WhatsApp and Zalo have their own container (`infra/docker-compose.yml`);
`voice`, `dot`, `claude_chat`, `vera_chat` and `vera_memory` have none and
arrive through the gateway.

| Source | Container | Path into `events` |
|---|---|---|
| telegram | `vera3-ingestor-telegram` | `insert_events()` (`ingestor_telegram/message_save.py`) |
| gmail | `vera3-ingestor-gmail` | `insert_events()` (`ingestor_gmail/mailbox_sync.py`) |
| slack | `vera3-ingestor-slack` | `insert_events()` (`ingestor_slack/store.py`) |
| whatsapp | `vera3-ingestor-whatsapp` | `POST /event/whatsapp` (`ingestor-whatsapp/delivery.mjs`) |
| zalo | `vera3-ingestor-zalo` | `POST /event/zalo` (`ingestor-zalo/delivery.mjs`) |
| vera_chat | `vera3-bot-telegram` | `POST /event/vera_chat` (`bot_telegram/brain.py`) |
| voice | — (listener on the laptop) | `POST /v1/voice/session` |
| dot | — | `POST /event/dot` |
| claude_chat | — (sync on the laptop) | `POST /v1/claude/session`: one event per session, a resend with more turns updates it (`claude-ingestor.md`) |
| vera_memory, claude | — | only `POST /v1/memory/remember`; `/event/…` refuses them |

## Ядро ингестора — `vera_shared.ingest`

Источник приносит своё: транспорт к API, курсор, разбор полезной нагрузки в
спецификацию события. Всё остальное берёт из общего ядра, а не переписывает.

| Модуль | Что даёт |
|---|---|
| `writer` | единственное место записи в `events` для всех источников (см. ниже). `insert_events()` — пачка с атомарным дедупом (`INSERT … ON CONFLICT (source, source_event_id) DO NOTHING`) и `valid_spec()` для отсева кривых спецификаций |
| `writer.storable` | текст и JSON события без NUL и одиночных суррогатов: из-за одного такого символа Postgres отвергал всю пачку |
| `writer.event_values` | одно правило подготовки строки события: NUL, потолки длины, пустой текст (`clean_text`), начальный статус (`START_STATUSES`) |
| `writer.add_event` / `write_event` / `write_event_once` | одно событие: в сессии вызывающего, в своей сессии, в своей сессии с id уже существующей строки при повторе |
| `authors` | `sync_author_entities()` — автор события → сущность в графе; дедуп по identifier за прогон, сбой графа не роняет приём |
| `loop` | `poll_forever()` — цикл опроса, который не падает без ключа |
| `authorship` | `resolve_author()` — таблица «источник → автор события» для графа |

### Одно место записи события (с 2026-12-26)

До этого в `events` писали шесть мест, и каждое по-своему: шлюз
(`gateway/events_repo.py`, `gateway/voice.py`, `gateway/claude_session_repo.py`),
пакетный писатель ингесторов, память (`memory/store.py`) и голосовые поручения
(`voice_commands.py`). Теперь все шесть зовут `vera_shared.ingest.writer`, а
маршруты шлюза SQL не держат.

| Вход | Вызов |
|---|---|
| `POST /event/{source}` | `events_repo.insert_event_once` → `write_event_once` |
| `POST /v1/voice/session` | `write_event` |
| выжимка сессии Claude | `claude_session_repo.upsert_session_event` → `write_event(update=…, where=…)` |
| ингесторы | `insert_events` |
| факт памяти | `memory.store.insert_fact_row` → `add_event` в транзакции под `lock_facts` |
| голосовое поручение | `voice_commands.create_command` → `add_event` в одной транзакции со строкой очереди |

Правило строки (`event_values`):

- **NUL и одиночные суррогаты** убираются из всех текстовых значений: текст,
  стенограмма, `account`, `category`, ключи и значения `metadata`,
  `content_extra`, `entity_hints`, `triage_metadata`.
- **Длина.** `content_text` режется по `MAX_CONTENT_CHARS`, `transcript_text` —
  по `MAX_TRANSCRIPT_CHARS`, короткие строковые колонки (`account`, `category`,
  …) — по своей длине в модели. Ключ дедупа `source` / `source_event_id` не
  режется: обрезанный ключ склеил бы два разных события.
- **Вложения Gmail.** `attachments.apply_blocks` дописывает текст вложений после
  тела письма блоками `--- attachment: имя ---` (`attachment_text.ATTACHMENT_OPEN`),
  и сумма счёта часто есть только там (`money.facts`). Поэтому `MAX_CONTENT_CHARS`
  действует только на текст до первого блока, а под блоки добавлено
  `attachment_text.MAX_ATTACHMENT_CHARS` (41 000: бюджет Gmail 40 000 знаков плюс
  заголовки до пяти блоков). Текст вместе с блоками — не больше 73 000 знаков;
  место, которое тело не заняло, достаётся блокам. Так вложение сохраняется, и
  когда строка `--- attachment: … ---` есть в самом теле письма.
- **Пустой текст** (`clean_text`): нет текста, пустая строка или одни пробелы —
  событие пишется с `content_text = ""`. Непустой текст по краям не
  обрезается.
- **Начальный статус** — из `START_STATUSES`, то есть из статусов events
  (`domain-model.md`). Обычный старт — `pending` (по умолчанию) и
  `media_pending`; память пишет `hidden` (факт агента ждёт владельца) и
  `superseded` (рядом с занятой похожей записью); `done` и прочие — для засева
  уже разобранных событий. У одиночных входов (шлюз, память, поручения)
  неизвестная строка — `ValueError`. В пачке (`insert_events`) событие не
  теряется: оно пишется как `pending`, в лог — ERROR с источником и статусом.
- **Поля** — только атрибуты `EventRow`. `metadata` (имя колонки) принимается
  и переводится в `metadata_`. У одиночного входа лишний ключ или оба имени
  сразу — `ValueError`; в пачке лишний ключ отбрасывается, при обоих именах
  берётся `metadata_`, событие пишется, в лог — ERROR с источником и именами
  ключей (без значений: в ключе gmail адрес ящика). Пачка теряет только
  событие без `source`, `source_event_id` или `occurred_at`.

Дедуп `ON CONFLICT (source, source_event_id)`, форма ответов и схема таблицы не
менялись, миграций нет. Коды ответов изменились там, где запись раньше падала
(см. ниже). Общий набор тестов на все шесть входов —
`tests/event_writer_cases.py`: на SQLite (`tests/unit/test_event_writer.py`) и
на Postgres (`tests/integration/test_event_writer_pg.py`). Вложения —
`tests/unit/test_event_money.py`, гонка голосового поручения (`_winner`) —
`tests/unit/test_voice_command_winner.py`.

#### Чем запись отличается от прежней

- **Коды ответов.** `/event/{source}` с NUL в `account`, `category` или
  `metadata`, с одиночным суррогатом, с `account` или `category` длиннее колонки:
  было 500, стало 201. `/v1/voice/session` и `/v1/voice/command` с NUL: было 500,
  стало 200. Текст длиннее 32 000 знаков обрезается, в ответе признака обрезки нет.
- **NUL и одиночные суррогаты** теперь чистятся на всех шести входах и во всех
  текстовых и jsonb-полях. Раньше это делал один вход; на остальных Postgres
  отвергал строку (у ингестора — всю пачку).
- **Потолок `content_text` 32 000** теперь ставит писатель на всех входах.
  Раньше каждый резал сам или не резал вовсе. Gmail резал тело до 32 000 и
  ставил шапку (`Author:`, `From:`, `Subject:` …) поверх, теперь 32 000 — вместе
  с шапкой: у письма длиннее потолка хвост тела короче на длину шапки (обычно
  несколько сотен знаков). Вложения не режутся общим потолком (см. выше).
- **Текст с блоками вложений Gmail** ограничен 73 000 знаков вместе. Раньше потолка
  в записи не было, был только бюджет `attachments.MAX_TOTAL_CHARS` = 40 000
  при чтении вложений; на этом бюджете ничего не меняется.
- **Короткие колонки** (`account`, `category`, …) режутся по длине в модели.
  Раньше слишком длинное значение давало ошибку базы и потерю записи.
- **Пустой текст** на всех входах — `""`; событие пишется.
- **Начальный статус** проверяется по `START_STATUSES`. Неизвестный: одиночный
  вход — `ValueError`, пачка — `pending` с ERROR в логе.
- **Лишние поля**: `metadata` становится `metadata_`. Неизвестный ключ:
  одиночный вход — `ValueError`, пачка — ключ отброшен с ERROR, событие
  записано.

Не изменилось и закреплено тестом: голосовое поручение при гонке. Если
параллельный повтор успел записать событие первым, вызов отдаёт id его события и
признак повтора (`voice_commands._winner`); событие без строки очереди —
`RuntimeError`.

Появилось 2026-08-26 по итогам ревизии. До этого в репозитории лежали ТРИ
контракта источника — две абстрактные базы (`shared/vera_shared/sources/base.py`
и `shared/vera_shared/connectors/base.py`) и таблица `sources` — и ни одну из
них не реализовывал ни один ингестор; этот же файл при этом велел новому
источнику реализовать первую. Все три удалены (миграция 023).

**Python-ингесторы записывают событие через ядро, а не через шлюз.**
`gateway /event/<source>` остаётся для вебхуков, записей бота (`vera_chat`),
Node-ингесторов WhatsApp и Zalo (у них нет доступа к базе) и внешних
отправителей (`dot`). Сессии Claude Code (`claude_chat`) идут не сюда, а в
`POST /v1/claude/session`: на сессию одно событие, и повтор с новыми репликами
его обновляет, а не пропускается (`claude-ingestor.md`). telegram, gmail и slack пишут
`insert_events()`. Раньше каждый носил свою копию дедупа — `SELECT … IN (:ids)`
плюс `s.add()`, то есть check-then-insert. У gmail это была реальная гонка:
`scripts/gmail_backfill.py` вставляет тем же способом и ходит параллельно
поллеру, так что вместо безобидного дубля выходил `IntegrityError` и потеря
всей пачки транзакции.

**Пачка — один INSERT, не один на событие.** `insert_events()` собирает
многострочный `VALUES`; поллер gmail тянет до `MAX_PER_RUN=500` писем за
прогон, и раньше это были 500 отдельных обращений к базе внутри одной
транзакции. Две детали, которые из этого следуют:

- `RETURNING` отдаёт только реально вставленные строки, но не говорит, какой
  из specs какой, поэтому возвращаются `(id, source, source_event_id)` и
  сопоставление идёт по ключу дедупа. По позиции было бы багом ровно в том
  случае, ради которого всё делается — когда часть пачки уже в базе.
- Специи группируются по НАБОРУ полей: многострочный `VALUES` требует
  одинаковых колонок, а источники заполняют разные. Добивать недостающие
  как `NULL` нельзя — это затрёт server-side дефолты. У одного источника
  форма обычно одна, так что групп почти всегда одна.

### Таблица авторства (`ingest.authorship`)

`resolve_author(source, metadata)` отвечает, чей это текст, и у ответа три
состояния: алиас автора, `OWNER` (владелец), либо `None` — «источник знает про
чужое авторство, но автора не достал», и тогда связь скипается.

Раньше это была цепочка `if source == …` в `graph/rel_extract.py` с
`return владелец` в конце: источник без ветки целиком приписывался Диме, тихо,
без ошибки и без лога. Trello так и жил. **Новый источник обязан добавить строку
в `AUTHOR_RESOLVERS`** — иначе весь его входящий поток повиснет на владельце.
Источника нет в таблице = автор всегда владелец; так и должно быть для «своих»
источников (`vera_chat`, `vera_memory`, `perplexity`, `voice`, `claude`).

## telegram

- Container: `vera3-ingestor-telegram`
- Mechanism: Telethon userbot (MTProto), single StringSession for the owner's account, stored encrypted in `telegram_sessions`.
- What it captures: every incoming + outgoing message in every dialog (DM, groups, supergroups, channels where the user is a member).
- Format: every message saved. Pure-text — as-is. Media — placeholder `[photo]` / `[voice:12s]` / `[video]` / `[sticker:😀]` etc. + `metadata.media_kind` + `media_meta`. Photo/voice/audio get `triage_status='media_pending'` so the media-worker (PR2) can download and run vision/whisper, then move to normal triage.
- Write path: both `message_save.save_message()` (live) and `backfill.backfill_dialog()` (manual `python -m ingestor_telegram.backfill`) write through `insert_events()` with the shared dedup key `(source, source_event_id)` = `("telegram", "tg:<chat_id>:<msg_id>")`. Until 2026-11 both did check-then-insert (SELECT, then `s.add()`), so a live message and a parallel backfill of the same dialog could race into an `IntegrityError` or a second decision on one trigger (rule 4). The live path skips `sync_message_entities()` when the row already existed; the backfill collects one dialog into a batch and still writes what it read before a mid-dialog failure.
- Catch-up (2026-12-25, `catchup.py`): Telegram gives a fresh connection only new updates, so what arrived during a
  deploy, a crash or a broken connection used to be lost. After every connection `Catchup` reads it in the background,
  live messages are handled in parallel. `starting_floor` takes the covered mark (`app_control`, key
  `telegram_covered:<slot>`, functions `load_mark` / `save_mark`); without a mark it takes the newest stored message
  of the account within 7 days (`last_saved_at`), otherwise it starts from now. The database is asked after connecting,
  so a slow query never blocks the connection. `reading_floor` steps back 20 minutes and never goes
  deeper than 7 days (an older gap is logged as an error and needs a manual backfill). `active_dialogs` lists the dialogs
  with a message after the floor (usually one request), people first, then groups, then channels. `read_missed` reads
  each of them oldest first, 200 messages per turn, one request a second, and passes to `save_message` only messages
  whose key is unknown (`known_keys`) and whose date is not before the floor, so nothing already stored and no old
  history is triaged or reacted to. A FloodWait is waited out.
  A closed chat (`CLOSED`: private, banned, no rights, invalid peer) is dropped with a warning. Any other failure is temporary:
  `ChatsUnread` repeats the pass after 5, 10, 20 s up to 15 minutes, reads only the chats still unread, and the mark
  stands still. When one chat failed 3 times and another can be read
  (one read in this pass, or `telegram_answers` reads one message of up to 3 others), that chat alone gets its own mark (`LaggingChats` in
  `catchup_lag.py`, `app_control` key `telegram_lagging:<slot>`, `load_lagging` / `save_lagging`) and the account moves
  on. A lagging chat is retried from its own mark after 30 minutes, then rarer, down to once a day, is never given up,
  and each failure is an ERROR in the log. The reading itself is in `catchup_read.py`. Service messages (joined, pinned)
  are skipped, as in live updates. The mark is the start of the last complete pass (saved again every minute, in case
  the first write was held back or failed), never the current moment, so an interrupted pass starts over and a message
  lost inside an open connection is still looked for after a restart. Every 30 minutes a sweep repeats the listing from the start of the previous complete pass
  minus 20 minutes and reads every dialog active since then, one request a second. A stored newest message proves nothing
  about the ones before it, and this way Telethon's own silent reconnects leave no hole. Lagging chats that are due are
  tried after it.
  A caught-up message older than `TELEGRAM_REACT_MAX_AGE_MINUTES` is stored and triaged but gets no reaction.
- Unsaved messages (2026-12-25, `message_spool.py`): when `save_message` fails (database restart, chat not resolved),
  `MessageSpool` keeps the message as an encrypted file (`pack_message` / `unpack_message`, key `TOKEN_SECRET`, bytes of Telethon's own format; `read_message` asks
  Telegram again by the chat and message ids in the file name when a new version cannot read them) in
  `/sessions/unsaved/<slot>/` on the `vera3_tg_sessions` volume and retries after 5, 10, 20 s and so on up to 15 minutes
  until it is stored. A refusal to name the sender is no failure: the message is stored as `(unknown)`. A changed session raises `SessionChanged`, so the file waits for the next connection.
  A database outage (`Fault.OUTAGE`) spends no attempt. After 10 attempts and 3 days the file moves to `stuck/` next to the others with an ERROR; it is never deleted. Moved
  back, it is retried after a restart. Files survive a deploy. If the disk refuses the file, the message stays in memory
  and the covered mark stands still, so the catch-up reads it again after a restart. Logs name only the error type and
  the count.
- Shared parts of the live path and the backfill are in `message_parts.py`: `media_of`, `body_text`, `sender_label`,
  `telegram_event_key`.
- Tools server: same container exposes `:8000/tools/*` for the agent loop (`list_dialogs`, `get_participants`, `get_chat_info`, etc.).
- Avatar backfill: `avatar_backfill.run_avatar_backfill(client)` runs as a slow background task on the same session — downloads entity profile photos (highest-degree first) into `entity_avatars` for the graph/dedup UI. Anti-ban: ~1 photo / `AVATAR_FETCH_INTERVAL_S` (default 4s), backs off on FloodWait, pauses with the owner's backfill switch (`is_backfill_paused`), and marks unresolvable/photoless entities `missing` so they're never retried. Env knobs: `AVATAR_BACKFILL_ENABLED`, `AVATAR_BATCH`, `AVATAR_FETCH_INTERVAL_S`, `AVATAR_IDLE_SLEEP_S`.
- History backfill: a one-shot queue walked every dialog back to 2025-06-01 (6067 dialogs, ~323k messages), completed 2026-06-29. The `backfill_jobs` queue, its worker, the seeder, and the dashboard `/backfill` page were retired afterwards (migration 009). Live ingestion covers everything since; to backfill again, re-apply migration 007 and restore the worker from git history.

## Потолок длины текста (gmail, voice, claude_chat)

До 2026-09-13 эти источники резали `content_text` до 8000 символов на входе:
за 30 дней 163 письма и 95 сессий Claude у потолка, хвост потерян навсегда
(восстановить нечем — его нет в базе). Теперь потолок один на всех —
`text_chunks.clip_content`, 32 000 символов (`MAX_CONTENT_CHARS`); LLM
триажа по-прежнему видит ≤8000 (голова + хвост), длинные события получают
векторы кусков. Подробности и цифры — `brain.md`, «Длинные тексты».
telegram/slack/trello свои `[:8000]` сохранили: у них до потолка не доходит
(max на проде 5.8 тыс.).

## gmail

- Container: `vera3-ingestor-gmail`
- Пометка прочитанным (2026-12-23), выключена по умолчанию. Подробности ниже, раздел
  «gmail: пометка прочитанным».
- Thread keys (2026-12-18): `metadata.thread_id` (Gmail `threadId`),
  `metadata.message_id` (`Message-ID`) and `metadata.in_reply_to`
  (`In-Reply-To`), parsed by `vera_shared.ingest.gmail_thread.thread_fields`.
  `/context/event` and search neighbours rebuild a mail thread from
  `thread_id` (index `ix_events_gmail_thread_time`, migration 097). Older
  messages are backfilled by `scripts/gmail_thread_backfill.py`
  (`deploy-ops.md`).
- The poller checks each active mailbox every 10 seconds by default
  (`GMAIL_POLL_S`, minimum 5). A slow mailbox skips its own overlapping ticks.
  OAuth access is cached in memory until one minute before expiry, discarded
  on credential changes and refreshed once on 401. Revoked grants and missing
  scopes need reauthorization. Other errors back off per mailbox.
- [Incremental sync](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.history/list)
  starts at `gmail_accounts.history_id`. Process all pages of new message IDs
  and restorations from trash, spam or drafts. Label changes such as marking a
  message read do not create arrivals. Only read operations are used on mail.
  Discard spam, trash and drafts at retrieval time. A 404 on a single message
  means it disappeared. Other GET failures prevent checkpoint advancement.
- Quarantine (2026-12-25, `quarantine.py`): one unreadable letter used to stop its mailbox for good. Now a failure of a
  single letter (`is_letter_fault`: parsing, a rejected row, an HTTP refusal for that letter) is counted in `BadLetter`,
  the other letters are saved and the cursor stands still. Attempts repeat after 30, 60, 120, 240 s. After the fifth
  `quarantine_event` writes a stub with the letter's own key: sender, subject, reason, `metadata.quarantine`
  (`reason`, `attempts`, `message_id`), and the cursor moves. An HTTP refusal must also last 6 hours, because it may be
  an outage. `fault_of` (`vera_shared/db/faults.py`, shared with the Telegram spool) sorts database errors into three kinds of `Fault`. `OUTAGE` (connection, lock,
  restart, full disk) never spends an attempt, the letter only waits. `RECORD` (refused data, SQLSTATE 22, 23, 54, or
  values that cannot become parameters) spends it. `UNCLEAR` (statement timeout 57014, a driver error without
  SQLSTATE) spends it too, but like an HTTP refusal it must also last 6 hours. While a letter waits, the full listing runs
  when that letter is due, not
  on every tick; if the stored cursor is absent or expired, history is read from a cursor kept in memory.
  A download that breaks off or cannot be unpacked is counted the same way, with the same 6 hours; the second one in a
  row, a missing connection, 401, 403, 429 and a silent database still back off the whole mailbox. `fault_reason` names
  only the error type. Find the stubs with `SELECT id, metadata->'quarantine' FROM events WHERE source='gmail' AND metadata ? 'quarantine'`.
- Charset (2026-12-25, `charset.py`): `decode_text` tries UTF-8, then the charset of the part (`declared_charset`:
  windows-1251, koi8-r, utf-16), then UTF-8 with replacement marks, or cp1251 when the bytes are clearly not UTF-8.
- On first connection, reconnection or a 404 on history, take a profile watermark
  **before** listing. Scan seven days for a new connection or the last completed
  scan with a 24-hour overlap (`GMAIL_CURSOR_OVERLAP_H`). A change during the
  scan replays from that watermark. Reconcile delayed search results five
  minutes after bootstrap, on worker restart and every six hours thereafter.
  Keep both cursors on errors or truncation. Each run writes at most
  `GMAIL_MAX_PER_RUN` new messages (default 500). A retry skips committed rows.
- New event keys include the mailbox scope. Old unscoped IDs still deduplicate
  within their mailbox. Attachment lookup accepts both formats. Backfill uses
  the same keys and does not advance the live cursor.
- In `poller.py`, `schedule` keeps a separate `Mailbox` for every active
  account. Each `Sync` (`mailbox_sync.py`) reads pages with `history_pages` in `gmail_api.py`.
  On `HistoryExpired`, `snapshot_id` anchors a scan through `list_pages`.
  The store checks `still_current` before writing. The shared Gmail ID
  helpers use `event_key` for insertion and `message_id` for retrieval.
- [Gmail quota](https://developers.google.com/workspace/gmail/api/guides/quotas)
  for an idle three-mailbox deployment is 18 history calls or 36 units per
  minute. Six mailboxes use 72 units. Additional pages cost 2 units for history
  or 5 for listing. Full reads cost 60 each, paced at least 0.8 s apart per
  mailbox (about 4500 units per minute against 6000, leaving room for lookups).
  The poller observes numeric Retry-After on throttling.
- [Gmail internalDate](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages)
  is stored as `metadata.gmail_internal_date_ms` (epoch milliseconds, null
  if unknown). It usually marks Gmail acceptance for SMTP delivery. Imported
  messages may have a different origin. Keep the sender's Date in
  `occurred_at` with the existing parse fallback, and local receipt in
  `received_at`. Report arrival latency separately from downstream decisions.
  The following read-only sample excludes unknown times from percentiles.
  Empty samples have no latency estimate.

```sql
WITH sample AS (
    SELECT extract(epoch FROM received_at)
           - (metadata->>'gmail_internal_date_ms')::numeric / 1000 AS seconds
    FROM events
    WHERE source = 'gmail' AND metadata->>'direction' = 'received'
      AND project = 'personal'
      AND received_at >= (now() AT TIME ZONE 'UTC') - interval '24 hours'
)
SELECT count(*) AS arrivals, count(seconds) AS measured,
       count(*) FILTER (WHERE seconds < 0) AS clock_skew,
       count(*) FILTER (WHERE seconds BETWEEN 0 AND 15) AS within_15s,
       percentile_cont(0.50) WITHIN GROUP (ORDER BY seconds) AS p50_s,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY seconds) AS p95_s
FROM sample
```
- Identity graph: собеседник каждого нового письма становится person-сущностью
  с alias `(gmail, email)` — см. `docs/identity.md`. Кросс-канальное слияние
  с telegram-сущностями — через LLM-предложения Веры в «Вера» → «Дубли».
- Accounts: 3 (два личных ящика Gmail и рабочий).
- Code layout (2026-11-12, поллер разделён 2026-12-26 — `gmail-poller.md`):
  `poller.py` — `schedule` и `main_loop`; опрос ящика `poll_account` —
  `mailbox_poll.py`; прогон `Sync` — `mailbox_sync.py`; `Mailbox` —
  `mailbox.py`; курсор (`build_query`) и дедуп по БД (`filter_new_ids`) —
  `gmail_cursor.py`; HTTP к Google —
  `gmail_api.py` (`refresh_access`, `fetch_message_ids`, `fetch_full_messages`,
  `fetch_messages`, `TokenRevoked`, `ScopeInsufficient`); MIME → событие —
  `message_parse.py` (`_extract_text`, `correspondent_of`, `_format_event`);
  SQL — `gmail_store.py` (`load_known_message_ids`, `load_pollable_accounts`,
  `mark_account_failed`, `mark_account_polled`). `ingestor_gmail.poller`
  эти имена не реэкспортирует: импортируйте их из модулей выше (2026-12-26,
  пульт, этап 8). Журнал поллера называет аккаунт
  по `gmail_accounts.id`, а не по адресу: адрес — персональные данные и не
  должен оседать в логах на уровне WARNING/ERROR.
- Critical caveat: tokens get revoked by Google if the OAuth app sits in
  "Testing" mode for >7 days idle. See `security.md` for re-auth flow.
- Jira diff markup (2026-10-09, `ingestor_gmail/html_text.py`): in a Jira
  description-change email the removed text is struck through and the added
  text underlined, but the `text/plain` alternative drops both, merging the
  old and new versions (LAM-264, event 510796: ADR 0014 "platform pays out"
  read as current next to ADR 0022). `message_parse._extract_text` now prefers an
  HTML part when the sender passes `is_jira_sender` (jira@*.atlassian.net)
  and `has_diff_markup` finds Jira's real markup: body classes
  `diff-removed`, `diff-added`, `diff-changed` (and legacy `diff-html-*`),
  plus the header's class-less inline styles (line-through on #ffebe6 =
  removed, background #e3fcef = added). `diff-changed` wraps a changed span:
  transparent when it holds nested removed/added, otherwise treated as added
  (current) text. Self-hosted Jira (e.g. jira@company.com) is not
  recognised: only jira@*.atlassian.net / atlassian.com. Non-Jira senders, bare `<s>/<del>`/line-through in
  newsletters and HTML above `MAX_DIFF_HTML_CHARS` (512 KB) keep the old
  path; `html_to_text`
  renders them as `[удалено: …]` / `[добавлено: …]` (constants
  `REMOVED_OPEN`, `ADDED_OPEN`). Live ingestion
  marks new events; the raw HTML is not stored, so existing events are
  re-marked only by a Gmail re-fetch: `scripts/reingest_jira_diff.py`
  (dry-run by default, backup + rollback, see `deploy-ops.md`).

## gmail: пометка прочитанным

Единственная запись в Gmail: снять `UNREAD` у одного письма. Архивации, удаления, отправки и
других меток нет, инструмента в MCP-хабе нет.

- Режим `GMAIL_MARK_READ` (`vera_shared.ingest.gmail_mark_read.mode`), один на `ingestor-gmail`,
  `dashboard` и `dispatcher`: `off` (по умолчанию и при неизвестном значении) | `dry_run` | `on`.
- Необязательный `GMAIL_MARK_READ_EXACT` для ограниченного пилота: JSON-массив до 10 точных пар
  `[{"account":"me@example.com","message_id":"abc123"}]` (пример синтетический). Не задан —
  прежний режим; явно заданный пустой/некорректный список не допускает никого. Разрешены только
  проверенные завершённые безвредные письма CI: в журнале `office_mail_items.data.mark_read_proof`
  есть факты исходного и зелёного прогона из ответа GitHub, совпадают репозиторий, репозиторий
  головной ветки, workflow, ветка, событие; нет доказательства — письмо не трогаем. Для разных
  прогонов требуется более новый зелёный номер и идентификатор. Старые записи без доказательства,
  важные/чувствительные письма, открытая задача разработчика, несоответствие режима между службами
  или пары ящик/письмо не допускаются. Ограничение доходит и до повторного watchdog-прохода.
  `dry_run` ничего не меняет. Само наличие списка не включает `on`.
  `gmail_mark_read.exact_scope` читает необязательный текст через `flags.optional_text`,
  сохраняя различие между отсутствующим и явно пустым значением. `ci_mark_proof.for_run`
  строит доказательство только из подтверждённых фактов провайдера; `ci_mark_proof.valid`
  проверяет его при разрешении точной пометки.
- Для обычного письма проверка начинается сразу после сохранённого решения. Если триаж ещё идёт,
  читается только его статус каждые 5 секунд первые 2 минуты, затем реже в пределах прежних
  14 минут 20 секунд. После `done` событие и квитанция перечитываются целиком, прежде чем спрашивать
  разрешение. Одна ожидающая проверка на письмо в процессе диспетчера, перезапуск процесса её
  прерывает. Для входящих Веранды проверка следует за сохранением письма без поручения.
  Если по личному письму задан вопрос, оно остаётся непрочитанным до решения. Разбор с ответом
  запускает ту же проверку, пока письму и его приёму не больше суток. Открытый вопрос,
  действие владельца или неразобранный ответ по-прежнему исключают пометку. Периодический поздний проход CI не меняется.
- Действие: `POST /internal/mark_read` в `ingestor-gmail` (`ingestor_gmail.mark_read`:
  `router`, функция `mark_read`), заголовок `X-Internal-Secret`. Тело — модель `MarkRead`
  (`vera_shared.ingest.gmail_mark_read`): `event_id`, `message_id`, `account`, `decision`, `exact`
  (отметка сохранённого решения). Ящик выбирается как в хабе, рабочие ящики IT STEP отклоняются.
  `off` отвечает 409 `mark_read_off`; `dry_run` проверяет всё и отвечает `would_mark`; `on`
  вызывает только `messages/{id}/modify` с `removeLabelIds=["UNREAD"]`. `marked` — только если
  в ответе есть список `labelIds` без `UNREAD`, иначе `not_confirmed`. Уже прочитанное письмо
  даёт `already_read` без записи.
- Разрешение перед обращением к Gmail, и в `dry_run`, а в `on` ещё раз прямо перед записью: `ingestor-gmail` (`permit_client`) спрашивает
  `POST /internal/mark_read/permit` у `dashboard` (`dashboard.console.inbox.mark_read_permit`:
  `permit`, `refusal`). Там из базы заново читаются событие и решение. Коды отказа:
  `mark_read_off`, `outside_exact_scope`, `event_not_found`, `event_mismatch` (источник, ящик или
  письмо не от этого события), `event_not_fresh` (`fresh`: письмо и приём не старше суток (карточку
  упавшего прогона берут не сразу), `decision_missing`, `decision_changed` (`stamp` всей квитанции другой или в
  `inbox_items` есть реакция, действие владельца или платёж), `not_admitted`, `work_account`
  (актуальная рабочая привязка ящика по правилам проекта, включая шаблон адреса, применяется
  даже до обновления проекта события). Нет ответа —
  502 `permit_unavailable`. Почта не трогается. Правило допуска лежит в
  `vera_shared.inbox.runtime_rapid`, а проверка перед записью остаётся в `dashboard`: ей нужны пометки
  разбора, и `ingestor-gmail` не импортирует `dashboard`. Адрес проверки виден там же, где пульт, и закрыт
  только `INTERNAL_SECRET`; он лишь читает.
- По самому письму `ingestor-gmail` отказывает: `labels_unknown` (нет `labelIds`, в нём не строки или `id` другого письма),
  `kept_for_owner` (`STARRED` или `IMPORTANT`), `has_attachments` (часть с именем файла или
  `Content-Disposition: attachment`; встроенная картинка тела письма — часть `image/*` с `Content-ID` и явным
  `Content-Disposition: inline` внутри `multipart/related` — файлом не считается; неоднозначные картинки и файлы рядом считаются), `attachments_unknown`.
- `on` требует scope `gmail.modify` у токена, иначе 403 `no_modify_scope`. Право
  выдаёт владелец, переподключая каждый ящик в пульте.
- Переподключение: «Офис → Коннекторы → Gmail → Переподключить» у нужного ящика, путь
  `gmail_connect` (`/sources/gmail/connect/{id}`) → `/api/gmail/start?mailbox={id}`. Номер ящика
  лежит в подписанном `state`. `gmail_scope_for` просит `gmail.modify`
  (чтение в него входит), рабочему ящику IT STEP только `gmail.readonly`; прежние права к новому
  токену не добавляются. Общая с Календарём часть в `google_consent` (`start_consent`, `read_consent`,
  `exchange_code`, `verified_email`): ответ Google принимается только с сессией владельца, со `state`
  не старше десяти минут и с PKCE того же браузера. `state` одноразовый: счётчик `gmail_consent` в
  `console_secrets` растёт до обмена кода, а запись токена сверяет его ещё раз под блокировкой. Из двух
  параллельных входов сохраняется только один, второй видит «Вход устарел». `complete_gmail_oauth` меняет токен последним шагом: отказ на экране Google,
  снятая галка, другой ящик (`wrong_mailbox`), рабочий ящик с лишним правом (`work_mailbox`) и сбой
  Google (`google_unavailable`, в том числе ответ не в JSON) оставляют старый токен, и приём идёт дальше. У живого ящика курсор
  истории сохраняется. Рабочему ящику кнопка видна, только если старый доступ перестал действовать.
  «Добавить ящик» новый рабочий ящик не подключает.
- Право в пульте: `save_gmail_refresh_token` в одной транзакции с токеном пишет в
  `console_studio_items` (`gmail_grant`) отпечаток токена, выданного с `gmail.modify`. Токен заменён
  в обход этого пути — `list_gmail_mailboxes` показывает «только чтение». Это только подпись:
  перед записью `ingestor-gmail` сам сверяет права токена у Google.
- Журнал `mcp_audit` (`target_kind=gmail_mark_read`): `message_id`, номер ящика в
  `gmail_accounts`, `event_id`, результат, был ли `UNREAD` до и после (`null` — неизвестно).
  Без текста, темы и адресов.
- Допуск письма: чистая функция `may_mark_read` (`vera_shared.inbox.runtime_rapid.mark_read_gate`).
  Главный признак — разбор уже окончательно счёл письмо неважным: входящее Gmail, готовый триаж,
  решение `memory` или `noise` с тихой реакцией, без карточки, вопроса, ошибки, пометки
  безопасности и проектного правила (кроме `veranda_mail`), без `attachment_names`, не из рабочего контекста. Дальше:
  - Письмо GitHub о падении прогона (`ci_notice` и тема вида «Run failed: workflow - ветка (sha)»,
    `RUN_SUBJECT`) этим и допускается: важность и `needs_action` триажа не учитываются. Заголовок,
    написанный человеком, заканчивается на `(Issue #N)` и проходит только по общему правилу.
    При `OFFICE_MAIL_INTAKE=on` пометку такого письма просит только приём, поэтому письмо из
    репозитория вне `OFFICE_MAIL_REPOS` или из недоверенного ящика остаётся непрочитанным.
  - Остальные письма, не только рассылки: `needs_action=false`, важность письма — целое от 0
    до 49, сигналы только `news`, `offer`, `event`. Тема триажа про деньги или документы держит
    письмо непрочитанным от важности 30; ниже (отчёты, кэшбэк, вакансии) не держит. Проектное
    правило `veranda_mail` только раскладывает письмо по проекту и пометке не мешает.
  - Чек об успешной операции (перевод, оплата, начисленный кешбэк, квитанция за рекламу) допускается тем же
    правилом, без отдельной копии: нужны те же `needs_action=false`, важность 0–49 и сигналы только `news`,
    `offer`, `event`; тема прямо называет факт завершённой операции («your receipt», «cashback credited», «квитанция за рекламу»,
    «чек об оплате», «перевод выполнен», «оплата прошла»). Просьбы, отрицания, ожидание проверки, подозрительные операции
    и сроки остаются непрочитанными. Общая защита чувствительных слов действует и для чеков: исключаются только
    распознанные слова разрешённой денежной операции; «должники», «зарплата», «документы», «виза» держат чек
    при любой важности.
    Для формальных банковских уведомлений о переводе, чеков Meta/OpenCode и уведомлений Bybit о завершённом
    кэшбэке или внутреннем переводе допускаются только известные полные форматы темы, без произвольных
    дописок. Название OpenCode в таком чеке не является кодом подтверждения; защита кодов в других темах
    не меняется. Письмо с файлом-вложением остаётся непрочитанным. Отметка ставится сразу после решения
    разбора, как у остальных писем.
  - Единственное исключение из потолка важности 49 — завершённый банковский чек: триаж оценивает настоящий
    чек BIDV высоко (50–100), поэтому важность для него не мерило. Письмо отмечается, если выполнены все
    условия: исходная тема целиком «Interbank transfer receipt» (или «Winthin BIDV transfer receipt»), отправитель
    подтверждён Gmail как `bidv.com.vn`, `needs_action=false`, важность целая 0–100, все сигналы — `event`
    с датой не позже сегодняшней (по времени Вьетнама), сумма перевода и сумма зачисления подписаны и равны
    (комиссия не считается), есть подтверждение завершения перевода и нет вложения,
    а решение разбора закрыто, как у остальных писем. Лишняя
    безобидная тема (проект, «бар») не мешает; документы, должники, зарплата, виза, безопасность, вход, темы
    «код», «коды подтверждения» и пароли держат письмо. Для чека с подтверждённым отправителем BIDV текст проверяется и при низкой важности:
    просьба, спор, ошибка или срочность отменяют пометку даже при статусе завершённого перевода.
    Если в тексте есть строки статуса, каждая должна содержать известное значение завершения. Когда строки
    статуса нет, завершение подтверждает отдельный двуязычный заголовок «Thông báo giao dịch thành công! /
    Notice of successful transaction» в тексте письма.
  - В обычных рассылках слова про деньги, вход, безопасность, документы и сроки ищутся только в теме: подвал любой
    рассылки говорит о паролях, ценах и условиях, и поиск по тексту не пропускал почти ничего.
    Что письмо о деньгах или входе при нейтральной теме, видит модель (темы и сигналы триажа).
  - Нет поля — нет допуска.
- Письмо «run failed», которое почтовый приём Офиса уже сверил с GitHub (в квитанции есть
  `ci_key`), идёт только по правилу `admitted` / `checked_key`
  (`vera_shared.inbox.runtime_rapid.mark_read_ci`). Без приёма (`OFFICE_MAIL_INTAKE` выключен или `dry`)
  `ci_key` нет, и действует общий допуск выше. Правило сверенного письма требует: точный отправитель (`failure_repo`) и тема вида «Run failed: workflow - ветка (sha)»
  (все 819 писем за 60 дней такие; заголовки людей GitHub дополняет `(Issue #N)`, `(PR #N)`), доверенный ящик, репозиторий из
  `trust.office_repos()`, готовый триаж, ссылки письма только на один прогон (`run_links`) и
  `ci_key` квитанции с тем же репозиторием и прогоном; названная в письме попытка должна совпасть.
  Правило владельца с 01.01.2027: «прочитано — это прочитано». Письмо отмечается сразу, как только
  сверка показала, что самому владельцу делать нечего; закрытия карточки, аренды исполнителя и исхода
  прогона письмо не ждёт. Итог берётся из журнала `office_mail_items`:
  - `notified`, `card_opened`: сбой записан в работу Офиса. Все карточки из `task_ids` существуют, не
    отменены, не личные и не ждут владельца (вопрос, ожидание, пауза владельца, имя из
    `waits.OWNER_NAMES` в любой роли). Держатель у карточки не нужен: свободная карточка, просроченная
    аренда, пауза исполнителя, ожидание другой карточки и служебное ожидание PM отметке не мешают.
    Пока карточка ждёт владельца, письмо остаётся непрочитанным: решение по нему за владельцем;
  - `ignored` с причиной `succeeded` (попытка зелёная) или `superseded_by_green`: делать нечего. Ответ
    относится к одной попытке: у нового сбоя своё письмо и `ci_key`, даже если карточка та же;
  - `ignored` с причиной из `ci_decision.NO_OWNER_ACTION`: письмо только сообщает. Это `pending`
    (попытка ещё идёт: о её настоящем сбое придёт своё письмо), `already_resolved` (PR уже закрыт или
    выпущен), `branch_without_card` (сбой рабочей ветки без карточки) и `not_failure`, если GitHub
    вернул `cancelled`, `stale`, `neutral` или `skipped`. Итог `not_failure` с `action_required`
    ждёт разрешения владельца репозитория и остаётся непрочитанным, как и запись без сохранённого итога.
  Остаются непрочитанными: ожидание сверки, `run_unavailable` (сверить не удалось), `jira_only`,
  `legacy_attempt_unproven`, копия с `copy_not_confirmed`, карточка ждёт владельца, приём выключен
  или сухой, нет подтверждения за сутки, любая пометка владельцу. Запреты по самому письму прежние:
  `STARRED`, `IMPORTANT`, вложения, рабочие ящики.
  Точный пилот (`GMAIL_MARK_READ_EXACT`) по-прежнему допускает только зелёный прогон с сохранённым
  доказательством: карточка в работе и информационные итоги в нём не отмечаются.
  Важность и `needs_action` триажа не учитываются: сбой уже проверен по GitHub.
  Вызов при включённом приёме: `after_ci` из `mail_intake_pass` (`run_once(on_bound=…)`) после `bind_attempt`; решение
  диспетчера по такому письму ещё не окончательное, и `after_decision` его пропускает (только при
  `OFFICE_MAIL_INTAKE=on`; иначе решение диспетчера окончательное и пометку просит он). `after_ci`
  вызывается для `notified`, `card_opened`, зелёных итогов и причин из `NO_OWNER_ACTION`, поэтому
  отметка появляется в том же проходе, что и сверка. Срок тот
  же, `WINDOW` (сутки от получения и времени письма). Сверка идёт раз в минуту, но при исчерпанном лимите
  GitHub или простое письмо может не успеть и останется непрочитанным.
- Повторный вопрос: `ask_later` (`dashboard.console.inbox.mark_read_later`) после каждого прохода
  приёма (раз в минуту). Он нужен для временного отказа и для письма, чья карточка ждала владельца.
  Одним запросом берёт до 500 новейших писем в пределах `WINDOW` с проверенной
  попыткой (`LINKED`, `NOTHING_TO_DO`, `INFORMATION`), вторым ответы из `mcp_audit`, третьим все их
  карточки. В `ask_again` не идут письма, у которых карточка не найдена, отменена или ждёт решения
  владельца (`waiting_decision_owner`), остальные идут, до 50 за проход;
  письма с запросом в работе (`in_flight`) пропускаются. Полное правило проверяется ещё раз в пульте,
  поэтому неизменный отказ не даёт ни запроса, ни строки журнала.
- Ответ окончательный, кроме временных (`TEMPORARY`: `NOT_ADMITTED`, нет разрешения пульта, Gmail
  недоступен, 429, 5xx): с ними письмо спрашивают не больше трёх раз. В `mcp_audit` одна строка на
  письмо и ответ (`target_id` = событие, повторы в `args.tries`); её пишет единственный процесс
  `ingestor-gmail` под замком, поэтому два пульта дублей не дают.
- GitHub повторно не спрашивают, кроме свежих писем с журналом `ignored/pending`:
  максимум пять прогонов за проход, каждый не чаще раза в пять минут. Только доказанная зелёная
  та же попытка меняет журнал на `succeeded`; это уточняет журнал и нужно точному пилоту, само письмо
  с `pending` уже отмечено. Новое
  подтверждённое письмо о завершении предварительной попытки разбирается штатно, не как дубль.
  После `WINDOW` (сутки) письмо остаётся непрочитанным, даже если владелец позже решит по карточке.
- Подлинность отправителя: приём сохраняет только домен `From` в `metadata.sender_verified`, если Gmail подтвердил и
  DMARC, и DKIM этого домена (`verified_sender`). Сами `Authentication-Results`, DKIM и SPF не хранятся. По этому полю
  диспетчер узнаёт настоящие письма о входе. Подпись поддомена отправителя тоже годится. У писем, принятых раньше, поля нет, письмам о входе его дописывает `sender_backfill`. Для пометки CI
  поле не используется. Перед пометкой `ingestor-gmail` уже читает письмо целиком, и
  `ci_unproven` (`ingestor_gmail.sender_proof`) проверяет письма, идущие по правилу CI: один `From`,
  в верхнем `Authentication-Results` от `mx.google.com` и `dmarc=pass header.from=github.com`, и
  `dkim=pass` с `header.i=@github.com` (один SPF не годится: его диапазоны общие), а в `Cc` адрес
  `ci_activity@noreply.github.com`. Это причина уведомления по документации GitHub; у писем об
  issue, PR, обсуждениях и релизах она другая. Иначе 409 `sender_unproven`. Кавычки допустимы
  только вокруг `header.b`. На остальные письма проверка не действует.
  Если Gmail сам поставил такому письму `IMPORTANT`, отказ `kept_for_owner` остаётся.
- Вызов: `after_decision` (`vera_shared.inbox.runtime_rapid.mark_read`) после сохранения решения в
  `rapid.process_event`, фоном. При первом разборе письмо и его приём должны быть не старше часа. Для разбора
  с полученным ответом действует предел в сутки. Хвост истории и ручной повтор исключены. Ошибка вызова пишется в лог и решение не меняет.
- Решение обычно сохраняется раньше конца триажа, поэтому вызов ждёт его в памяти процесса
  (`TRIAGE_WAITS`, до 15 минут) и затем заново читает письмо и решение. Не дождался или процесс
  перезапущен — письмо остаётся непрочитанным.
- Живой диспетчер (`services/dispatcher`) идёт через тот же `rapid.process_event`.

## instagram

Личный Direct, по умолчанию выключен: `INSTAGRAM_DIRECT=on` запускает цикл `instagram-direct`
([instagram.md](./instagram.md#приём-direct)). Прежний сборщик работал 2026-06-09 около четырёх часов,
его код удалён 2026-12-25. Ключ события прежний (`ig:<диалог>:<сообщение>`), повторов со старыми
событиями нет. В списке действующих источников его нет, подпись старых событий даёт
`source_registry.unlisted`. Таблица `instagram_sessions` не используется и не удалялась.

## trello

Приём удалён 2026-12-25 (решение владельца); код — в истории git. Сохранённые события
читаются и ищутся как прежде, название и значок остаются (`source_registry.unlisted`,
`ui/icons.py`). Таблица `trello_boards` не удалялась.

## slack

- Container: `vera3-ingestor-slack`
- Mechanism: опрос Web API (`slack.com/api`) раз в `SLACK_POLL_S` (300 с).
  Токен **пользовательский** (`xoxp-`), не бот: Вера должна видеть то, что
  видит Дима, включая личку и приватные каналы, где бота нет.
- **Подключение — из дашборда**, а не правкой файла на сервере:
  `/sources/slack` → «Подключить» → `/api/slack/start`. Токен проверяется
  через `auth.test` ДО сохранения (иначе опечатка молча легла бы в БД, а
  поллер раз в десять минут писал бы «нет доступа» в лог) и хранится в
  `slack_auth` под `crypto` — как сессии telegram и instagram. Повторное
  подключение обновляет строку по `team_id`, а не плодит вторую: курсоры
  каналов при этом целы, история заново не поедет.
  Токен не логируется и в HTML не возвращается никогда.
- Отзыв токена гасит строку (`is_active=false` + `last_error`) — иначе дашборд
  показывал бы «подключено», пока в логе контейнера каждые десять минут «нет
  доступа». Порядок источников токена: активная строка `slack_auth`, иначе
  `SLACK_USER_TOKEN` из окружения (запасной путь, чтобы уже подключённый
  источник не отвалился от появления таблицы). Если таблицы ещё нет — деплой
  привозит код раньше, чем накатывается миграция, и это окно повторится с
  каждым новым источником — в лог идёт одна строка «накати миграцию 025», а не
  трейсбек asyncpg, и поллер берёт токен из окружения.
- Сбой одного канала (2026-12-25) не обрывает обход: `poll_once` пишет в `slack_conversations.last_error` имя ошибки,
  курсор этого канала не двигается, остальные каналы читаются. То же с тредом в `poll_threads`: сбойный уходит в конец
  очереди со своим курсором. Отказ в доступе (`SlackAuthError`) по-прежнему останавливает весь прогон.
- **Контейнеру нужен `TOKEN_SECRET`** — тем же ключом дашборд шифрует токен при
  подключении. Пропустишь в compose — строка в `slack_auth` есть, а поллер
  пишет «нечем расшифровать токен». Такую ошибку он НЕ считает порчей строки и
  подключение не гасит: это настройка, а гашение заставило бы вводить токен
  заново без толку. Поймано вживую при первом подключении через UI.
- **Лимиты — почему схема вообще жива.** С 29.05.2025 Slack срезал
  `conversations.history` и `conversations.replies` до 1 запроса в минуту и
  15 объектов за запрос — но только у приложений, распространяемых ВНЕ
  Marketplace. Внутренние (custom) приложения своего же воркспейса под это не
  попадают: им остаются 50+ req/min и `limit=1000`. Приложение внутреннее и
  **не публикуется**; если это изменится, опросная схема станет негодной и
  переходить придётся на экспорт.
- Права user-токена: `channels:history`, `groups:history`, `im:history`,
  `mpim:history`, `channels:read`, `groups:read`, `im:read`, `mpim:read`,
  `users:read`, `users:read.email`, `reactions:read`, `files:read`.
- Каналы: **все, где владелец состоит** (`users.conversations` —
  public/private/im/mpim). Новый канал подхватывается сам, покинутый гаснет
  `is_active=false`; строка с курсором остаётся, чтобы возвращение в канал не
  начинало историю заново. У лички своего имени нет — берётся имя собеседника.
- **Нечитаемый канал перестаёт долбиться (12.09.2026).** `Slackbot` — это
  псевдо-личка: Slack отдаёт её в `users.conversations`, но
  `conversations.history` по ней всегда возвращает `channel_not_found`.
  Опрос раз в 5 минут писал из-за этого **240 ERROR в сутки**, и настоящие
  сбои тонули в них. Теперь `slack_channel_unreadable` (в
  `vera_shared.ingest_policy`, рядом с денай-листом) распознаёт
  `channel_not_found` / `not_in_channel` / `is_archived` как «канала для нас
  нет», такой отказ логируется WARNING, а не ERROR, и следующие
  `SLACK_UNREADABLE_RETRY_H` (24) часа канал пропускается целиком
  (`poller.skip_unreadable` — чистая функция, решает по прошлой ошибке и
  времени последней попытки). Не «никогда»: в канал могут вернуть, и тогда
  он оживёт сам на очередной пробе. Гасить `is_active` вместо этого нельзя —
  `upsert_conversations` поднимает флаг обратно на каждом синке, потому что
  Slack по-прежнему отдаёт канал списком. Замерен был только
  `channel_not_found` на `Slackbot`; `not_in_channel` и `is_archived` добавлены
  по смыслу — у обоих `conversations.replies` отказывает так же, как
  `conversations.history`, так что пропуск ничего не теряет. Ради этого же
  `poll_once` вынесен из замыкания `main_loop` в модуль: отсев проверяется
  тестом, а замыкание для теста недостижимо.
- Курсор — `last_ts`, **`ts` последнего разобранного сообщения**: у Slack это
  одновременно время и идентификатор сообщения в канале, поэтому хвост не
  теряется при всплеске активности (та же грабля, что у gmail с date-granular
  `after:`). Первый прогон берёт `SLACK_BOOTSTRAP_DAYS` (7) назад.
- Бэклог глубже страницы разбирается пагинацией по `next_cursor` в том же
  прогоне, до `SLACK_MAX_PAGES` (20) на канал. Каждая страница пишется сразу, той же
  транзакцией меняются курсор и недочитанный промежуток (`load_gaps`, `save_cursor`;
  документ `slack_history_gaps` в `console_studio_items`). Slack отдаёт историю от новых к
  старым, поэтому курсор встаёт на самое новое, а середина между ним и прежним
  курсором остаётся промежутком. Следующий обход читает новое, затем промежутки
  с места остановки, в том же пределе страниц; под курсор за корнями тредов
  заглядывает, когда промежутков нет.

### Треды — обязательная часть, а не тонкость

`conversations.history` **не отдаёт ответы в тредах**: приходит только корневое
сообщение с `reply_count` и `latest_reply`. Больше того — тред, чьё корневое
сообщение старше курсора, в истории **не появится вовсе**, сколько бы новых
ответов в нём ни было. Поллер, который читает только историю, не увидит ни
одного обсуждения, а в Slack решения принимаются именно в тредах: в мозг попали
бы заголовки без содержания.

Поэтому корневые сообщения тредов берутся под наблюдение в `slack_threads`
(миграция 024), и ветки опрашиваются отдельно через `conversations.replies` со
своим курсором `last_reply_ts`. Два потолка, оба про расход вызовов, а не про
полноту: `SLACK_THREADS_PER_RUN` (20 тредов на канал за прогон) и `SLACK_THREAD_WATCH_DAYS` (21 день с
последней активности). Живые треды (ответ за `THREAD_LIVE`, 2 дня) занимают прогон первыми, четверть мест
остаётся давним (`pick_threads`); внутри группы первыми идут те, что дольше не проверялись. До 30 живых тредов
канала проверяются за два обхода. Ответ в давнем треде приходит с задержкой, а не теряется.
Тред, чей корень есть в прочитанной истории, читается только при `latest_reply` новее `last_reply_ts`
(`has_unread_replies`, 2026-12-25) и иначе места в прогоне не занимает. Корень старше прочитанного:
`latest_reply` неизвестен, тред читается как раньше.

Первый ответ часто приходит, когда корень уже прочитан без ответов (2026-12-25). Поэтому история читается глубже
курсора (`listing_floor`): каждый опрос на сутки (`THREAD_LOOKBACK_S`), раз в час (`THREAD_DEEP_EVERY_S`) на весь срок
наблюдения. Событиями становятся только сообщения новее курсора (`newer_than`), у остальных берётся лишь тред. Первый
ответ на корень старше суток виден с задержкой до часа, на корень старше 21 дня не виден.

### Что становится событием

- `source_event_id` = `<channel_id>:<ts>` — глобально уникален, дедуп бесплатный.
- For newly ingested messages, `metadata.permalink` stores the canonical Slack URL returned by `chat.getPermalink` using the existing user token. A lookup failure leaves the event ingest and cursor intact; existing events are not backfilled. Search exposes a `source_url` only when the stored URL matches the event channel and timestamp. `PermalinkBudget` bounds optional requests to 10 seconds and stops them after two errors per poll cycle, including thread replies. Remaining messages are ingested without links when the budget is exhausted; no permalink retry/backfill is included.
- Разметка Slack разворачивается в читаемый вид (`mapper.unwrap`): `<@U123>` →
  `@Имя Фамилия`, `<#C1|general>` → `#general`, `<https://…|текст>` →
  `текст (url)`. Без этого и выжимка, и поиск по мозгу работали бы по мусору.
- Не событие: служебные записи канала (`channel_join`, `channel_topic`,
  `pinned_item`, `huddle_thread` и прочие из `mapper.NOISE_SUBTYPES`) и всё, у
  чего есть `bot_id` либо `subtype=bot_message`. Это тот же класс шума, что
  `updateCard` с одной сменой `pos` у Trello.
- Файлы попадают строкой `[файлы] имя, имя`; реакции — в `metadata.reactions`.
- Авторство: `message.user == auth.test.user_id` → `author_role=self`, иначе
  `counterparty` с `author_label` = `real_name` (кэш имён в поллере, иначе
  `users.info` звался бы на каждое сообщение).
- Identity: автор → person-сущность с alias `(slack, user:<U…>)`, и — если в
  профиле есть рабочий email — она **прицепляется к уже существующему человеку**
  по алиасу gmail вместо новой записи (`upsert_entity_linked`, см.
  [identity.md](./identity.md)). Оттуда же в атрибуты идут `phone`, `title`,
  `tz`. `sender_id` в
  метаданных — общая с telegram/instagram форма, на неё смотрит
  `ingest.authorship`.
- Денай-лист каналов: `ingest_policy.is_ignored_slack_channel()` — базовый
  список служебных названий (`alerts`, `ci`, `deploys`, `sentry`, …) плюс
  `SLACK_DENY_CHANNELS` под конкретный воркспейс. Личку денай-лист не касается.
  Нужен с первого дня: Slack — самая ботовая среда из подключённых, и без
  фильтра повторилась бы история с `@leomatchbot` (см. «Ingest denylist»),
  только объёмом больше.
- Хаддлы: аудио через API не отдаётся. Разговор в хаддле попадает в мозг
  слушателем как голосовая сессия (`slack.exe` уже в `VERA_ALLOW_APPS`), то
  есть текст Slack и голос Slack приходят двумя разными источниками и между
  собой не связаны.

### Модули ingestor-slack

| Файл | Что делает |
|---|---|
| `client.py` | `SlackClient` — только транспорт: токен, ретраи, 429 по `Retry-After`, пагинация. `SlackAuthError` на `invalid_auth`/`token_revoked`/`missing_scope` (ретраить бессмысленно), `SlackApiError` на остальное. Slack отвечает 200 даже на ошибку, поэтому разбирается тело, а не статус |
| `mapper.py` | `message_to_event()` — упаковка в контракт `events`; `unwrap()` — разметка Slack → текст; `is_noise()` — служебное и ботовое; `parse_ts()` — `ts` → наивный UTC |
| `store.py` | Состояние обхода: `upsert_conversations()`, `load_gaps()`, `save_cursor()`, `watch_thread()`, `due_threads()`, `save_thread_cursor()`, `save_events()`; `kind_of()` — тип канала |
| `poller.py` | `poll_conversation()` — прогон по каналу и решение о курсоре; `poll_threads()` — догон ответов в наблюдаемых тредах; `PermalinkBudget`; `bootstrap_ts()`; `main_loop()`. Реэкспортирует имена из трёх модулей ниже |
| `slack_profiles.py` | `Profiles` — кэш профилей (имя плюс email/телефон/должность для связывания каналов) |
| `slack_events.py` | `events_from()` — сообщения канала → спеки событий плюс permalink в пределах `PermalinkBudget` |
| `slack_cursor.py` | `newest_ts()`, `oldest_ts()`, `pick_threads()`, `skip_unreadable()` — чистые решения о курсоре, очереди тредов и нечитаемом канале |

Состояние обхода — `SlackConversationRow` и `SlackThreadRow`
(`shared/vera_shared/db/models_sources.py`, таблицы `slack_conversations` и
`slack_threads`, миграция 024).

## zalo

Личный Zalo: `vera3-ingestor-zalo`, неофициальный клиент zca-js, события через `POST /event/zalo`.
Ключ дедупликации — хэш аккаунта, чата и номера сообщения. Автор — алиас `(zalo, user:<id>)`.
Подробности, риск и отключение: [zalo-personal.md](zalo-personal.md).

Доставка в gateway у WhatsApp и Zalo одна (`outbox.mjs`, две одинаковые копии, сверяет `tests/unit/test_messenger_outbox.py`): ответ 4xx, кроме 401, 403, 404, 408 и 429, — окончательный отказ, событие остаётся зашифрованным на диске с кодом и временем, не повторяется и считается в статусе как `rejected`; 401, 403, 404, 408, 429, 5xx, обрыв сети и неверный ответ повторяются с паузой от 3 с до 5 мин, и только они включают `delivery_error`. Пульт показывает `rejected` у WhatsApp (и у каждого аккаунта) и у личного Zalo строкой «Не принято: N», только когда число больше нуля. Колонки отказа (`rejected`, `rejected_at`) старая база получает через `upgrade` одной транзакцией: обрыв посередине оставляет прежнюю таблицу, следующий запуск повторяет шаг целиком; базу, где есть только `rejected`, он дополняет.

## whatsapp

Личный WhatsApp: `vera3-ingestor-whatsapp` на Baileys (Node), события через
`POST /event/whatsapp`, состояние подключения — `POST /event/whatsapp/status`
(`gateway/events.py`). Медиа media-worker читает через сокет `wa_control`. Исполнители Офиса читают переписку через
`room_whatsapp`, а сообщения, ответы и реакции идут через `room_task_outgoing` (сокет `wa_send`).
Подробности: [owner-inbox.md](owner-inbox.md), [event-money.md](event-money.md).

## voice (ноутбук)

- Контейнера нет: приём в gateway — `POST /v1/voice/session` (см. `api.md`).
  Клиент — `vera-listener/` на ноутбуке (подробно: [listener.md](./listener.md)),
  слушает микрофон и системный вывод
  (WASAPI loopback), распознаёт локально и шлёт одну сессию под
  `X-Internal-Secret`.
- В `events` уходит **выжимка** (кто, через что, о чём, ход разговора, решения,
  договорённости, цифры, ключевые цитаты), а не дословная расшифровка.
  Осмысление делается на приёме (`chat:smart`, strict json_schema); сырой текст
  на сервере не хранится и удаляется на ноутбуке после отправки.
- **Длинная расшифровка сворачивается, а не обрезается** (`gateway/voice_distill.py`).
  До 2026-08-26 здесь стоял срез `[:60_000]` без лога и без отметки: по
  арифметике ≈12.6 символа на секунду речи это ≈80 минут суммарной речи по обеим
  дорожкам, тогда как предохранитель на ноутбуке отдаёт сессии до 120 минут.
  Терялся ХВОСТ — та часть, где «значит, договорились так», сроки и суммы.
  Теперь `windows()` режет расшифровку по границам реплик на окна по
  `WINDOW_CHARS` (35 тыс.), `distill()` осмысляет каждое и вторым проходом
  сливает частичные выжимки в одну. Не удалось слить моделью — склейка
  механическая (`_stitch`), событие всё равно полное. Аварийный потолок
  `MAX_WINDOWS` (12 окон ≈ 9 часов речи) ставит `truncated=true` в метаданные и
  предупреждение в лог: молчаливой потери больше нет.
- **Имена правит выжимка** (2026-12-12). NPU не принимает подсказку с именами
  (см. listener.md), поэтому в оба промпта свёртки добавлен справочник
  (`names_block`, до 3000 символов, ~1000 токенов на вызов; новых вызовов нет):
  ручные термины из `app_control.voice_name_terms` (через запятую) и до 80 людей
  из рабочих проектов за 30 дней (`vera_shared/graph/voice_names.py`). Не
  прочитался — разговор принимается без него. Стенограмма в `content_extra`
  остаётся как услышана. Код: `load_voice_names` и `merge_names` (выборка и дедуп),
  `gateway.voice.name_reference` (сбой не теряет разговор), `names_block` (промпт).
- В метаданных видно работу осмысления: `transcript_chars`, `windows`,
  `truncated`, `distilled`, `merged` (`llm` либо `mechanical`), `parts`.
- Тело события собирает `voice.body_text()`: сводка, участники, темы, решения,
  договорённости, числа, ход разговора (`outline`) и цитаты. Именно этот текст
  и увидит поиск по мозгу.
- **Части одной встречи связаны.** Предохранитель по длительности
  (`VERA_MAX_SESSION_S`, 2 ч) режет трёхчасовую встречу, но следующая сессия
  продолжает ту же встречу: `meeting_id` общий, `part` растёт. Разрез по тишине
  или смене приложения — новая встреча. Без этого две половины лежали бы в
  мозге как два независимых события.
- Дедуп по `started_at+app+window_title`, поэтому повтор из офлайн-очереди
  не двоит событие.
- `nature` для источника задан детерминированно — `conversation_with_me`
  (`brain_triage/postprocess.py`): разговор у ноутбука ничем другим быть
  не может, гадать модели не о чем. Поиск при этом voice не отбрасывает
  (созвоны ищутся, `kind=call`) — см. `brain.md` → «API контекста».
- **Проект записи решает содержание разговора.** Триаж получает только выжимку
  одного события, прошлых записей в промпте нет, окно видно одной строкой «Где:».
  До 2026-12-25 промпт описывал Диму как директора IT STEP, относил к `itstep`
  «команду» и не упоминал его личные системы, поэтому разговор об Офисе, PM и
  лимитах моделей получал `itstep` и закрывался как рабочий. Теперь
  `build_single_prompt` (`brain_triage/prompts.py`) для `voice` берёт
  `VOICE_TRIAGE_PROMPT_TEMPLATE`: окно лишь подсказка, личные системы и неясный
  разговор — `other`, академия IT STEP и Sintegrum/SintOS — `itstep`. Личная
  «Академия финансовой грамотности» — тоже `other`. Вызов модели тот же
  один, остальные источники идут по прежнему `TRIAGE_PROMPT_TEMPLATE`.
  `other` не ложный проект: Офис ищет проект по названиям в тексте
  (`resolve_project`), а без них передаёт запись на уточнение. Финансовую академию
  `resolve_project` по названию не знает, её записи идут на уточнение.
  Названия IT STEP, Sintegrum, SintOS, SINOS, SinHRM в тексте или заголовке окна это догадка
  (`console/inbox/policy.names_work`): пока решения нет, запись скрыта от личных списков, рабочая она или личная,
  решает диспетчер ([server-dispatcher.md](server-dispatcher.md#слова-it-step-и-sinos)). Старые записи не переразбираются.

## claude_chat (транскрипты Claude Code)

- Контейнера нет: `scripts/claude_chat_sync.py` живёт на ноутбуке — файлы
  `~/.claude/projects/**/*.jsonl` есть только там. Шлёт сессию целиком в
  `POST /v1/claude/session` (статус — `GET /v1/claude/session/{id}`); шлюз пишет
  одно событие-выжимку на сессию и при повторе с новыми репликами обновляет его
  (`claude-ingestor.md`). Отличается от источника `claude`: тот — факты,
  которые агент сохраняет через MCP (`/v1/memory/remember`, прежнее имя
  `/v1/claude/remember`), а этот — выжимка переписки.
- Курсор — смещение в БАЙТАХ по каждому файлу, в `~/.claude/vera_sync_state.json`.
- Три грабли, все поймано вживую 2026-08-26 (синк не работал ни разу с момента
  появления, 259 событий в мозге были от другого пути):
  1. **Секрет читался только из окружения**, хотя `--setup` создаёт
     `~/.claude/vera_sync.env` и просит его заполнить. Файл не читался никогда →
     каждый запуск давал HTTP 401 («85 errors, 0 posted»). Теперь порядок как у
     слушателя: окружение важнее файла, но файл читается.
  2. **Курсор двигался на размер файла даже при провале отправки** — и это было
     записано в комментарии как намеренное («don't loop forever on bad lines»).
     Один 401 или обрыв сети молча съедал весь хвост навсегда: та же грабля, что
     чинили у gmail с date-granular `after:` и у Trello. Теперь курсор идёт
     только за успешно отправленным; битая строка (не разобрался JSON) —
     ядовитое сообщение, её пропускаем, а сбой транспорта обрывает файл.
  3. **`--dry-run` подменял отправку на успех И сохранял состояние** — то есть
     «посмотреть, что будет» съедало бэклог: следующий настоящий прогон видел
     216 строк вместо 25 069. Теперь сухой прогон курсор не трогает.
- **Cloudflare режет по подписи клиента.** С `User-Agent: Python-urllib/3.12`
  шлюз за Cloudflare отдаёт `403 error code 1010` («banned based on your browser
  signature»); `curl` проходил, поэтому ручная проверка ничего не показывала.
  И скрипт, и слушатель теперь называют себя своим именем
  (`vera-claude-sync/1.0`, `vera-listener/1.0`) — честнее подделки под браузер.
- Время: транскрипты Claude несут метку со зоной (`…Z`), а `events.occurred_at`
  — `timestamp WITHOUT time zone`. asyncpg на tz-aware падал DataError, и шлюз
  отдавал **500 на клиентские данные**. Теперь `RawEvent` нормализует к
  наивному UTC на приёме (это соглашение всего проекта), и скрипт тоже шлёт уже
  наивный — 500 на входных данных это баг сервера, а не клиента.
- **Шлёт по событию на сообщение.** Для 66 файлов это ~11 700 сырых реплик.
  Саммари по сессии вместо сырой переписки — отдельная задача.

## dot (агент Dot, 07.12.2026)

- Контейнера нет. Dot сам шлёт разрешённые события в `POST /event/dot`
  с `X-Internal-Secret`, по одному на факт, с уникальным `source_event_id`.
- Историю чатов не импортируем и доступы не расширяем: владелец разрешил
  только новые события (карточка Офиса `vera-dot-source-20261206`).
- Источник «свой»: строки в `AUTHOR_RESOLVERS` нет, автор — владелец, как у `claude`.
- Событийный, без «свежести»: тишина — не авария.

## vera_chat

- Not an external source. Bot writes user prompts AND Vera's replies here.
- `metadata.forwarded` is true for a text the owner forwarded: it is not his own order (`request_terms.from_owner`).
- Used by `brain-search` to retrieve the last N pairs as conversation context.

## vera_memory

- Not an external source. The agent loop's `memory.remember(fact)` tool writes here when it derives a non-obvious truth, through `remember_fact(trusted=False)` (hidden until the owner confirms; see `memory-entry.md`).
- `POST /event/vera_memory` and `POST /event/claude` are refused (400): memory facts are written only via `/v1/memory/remember`.

## perplexity (one-shot)

- `scripts/import_perplexity.py` — imports Perplexity MD exports as events.
- Source name = `perplexity`. Run once when there's a new bundle.

## Квитанции SePay для Veranda

`is_sepay_sender` узнаёт по числовому ID и имени бота `@autopay_telebot`
во входящих из Telegram. Триаж сохраняет принадлежность этих событий к Veranda
вне известных чат-папок. Для подтверждённого рабочего чата или аккаунта IT STEP
сохраняется рабочий проект. `is_veranda_sepay` дополнительно проверяет формат
квитанции. Обычная квитанция содержит поля операции и
отдельную ссылку на транзакцию на `my.sepay.vn`. Для такого сообщения используется
проект Veranda и сохранение в памяти без поручения или ответа. Сообщения об ошибках
и безопасности идут на обычный разбор.

## Ingest denylist (в мозг не пишем)

`vera_shared.ingest_policy` — два уровня, оба применяются в
`message_save.save_message()` ДО записи события (в отличие от `media_policy`,
где событие сохраняется, но не распознаётся картинка):

- `is_ignored_sender(username)` — по автору сообщения;
- `is_ignored_chat(chat_username, chat_title)` — **весь чат целиком**, обе
  стороны переписки.

Матчинг по username (стабилен, в отличие от имени), регистр и ведущий `@`
не важны; для чата дополнительно по началу названия — у ботов username
есть не всегда.

**Почему нужен уровень чата.** 2026-08-02 в очередь распознавания хлынул
`@leomatchbot` (Дайвінчик, бот знакомств): ~800 анкетных фото в сутки, при
том что vision столько не переваривает в принципе — очередь выросла до 1366.
Чат приватный, поэтому ни правило про вещательные каналы, ни денай-лист
шумных групп его не ловили. Фильтра по отправителю тоже мало: исходящие в
таком чате — 👎-свайпы самого владельца, у них `sender_username` его
собственный. Дима: «весь чат в игнор поставь». Вычищено 4037 событий
(+3259 эмбеддингов каскадом), очередь 1366 → 561.

Сейчас в списке: `verandamybot`. Добавлен 2026-07-31 (Дима: «@VerandamyBot
исключи из мозга вообще») — служебный бот сыпал машинными уведомлениями в
рабочие чаты: 6050 событий («Веранда сотрудники» 5132, «VerandaBot» 736,
«Старшие и отчеты» 182). Для личной памяти это шум: раздувает базу, ломает
поиск, жжёт бюджет триажа, а сами факты есть в системе-источнике. Историю
вычистили (события + эмбеддинги каскадом + сущность #8604 с алиасами и
членствами); 2 сообщения ДРУГИХ авторов, где бот лишь упомянут, сохранены.

Чтобы добавить ещё источник:

- шумит только бот → username в `_IGNORED_SENDER_USERNAMES`, чистка
  `DELETE FROM events WHERE metadata->>'sender_username' ILIKE '<username>'`;
- мусорят обе стороны → `_IGNORED_CHAT_USERNAMES` (или
  `_IGNORED_CHAT_TITLE_PREFIXES`), чистка
  `DELETE FROM events WHERE metadata->>'chat_title' ILIKE '%<название>%'`.

`event_embeddings` уйдут по каскаду, `relationships.derived_from_event_id`
обнулится.

## Authorship contract (telegram / gmail / instagram / trello / slack / voice)

Instagram uses `author_role=unknown`, `direction=unknown` and the label
`Неизвестный автор` if a missing ID prevents attribution. A known incoming
ID without a matching username keeps `counterparty` and the same neutral
label. In both cases `sender_username` is null.

For identified authors, conversational events use these fields.

- `content_text` first line: `Author: <label> [<self|counterparty>]`
- `metadata.author_role` = `self` | `counterparty`
- `metadata.author_label` = `Я` (for self) | `@username` | from-address | fallback chat_title

This exists because `chat_title` in a personal chat = the *other* party, but a
`direction=sent` message in that chat is authored by the owner, not by the
counterparty. Consumers (the agent loop, dashboards, ad-hoc SQL) must look at
`author_role`, never at `chat_title`, to decide who wrote a message.

Migration that backfills both fields + the content_text prefix:
`infra/migrations/005_author_role.sql` — idempotent (guarded by
`content_text NOT LIKE 'Author:%'`).

## Adding a new source

Мера — последний добавленный источник: Trello (коммит `6a6bcf1e`) стоил 20
файлов и 1098 строк, из них ~250 строк были копипастой. Ядро
(`vera_shared.ingest`) эту часть забрало; ниже — то, что осталось.

**Своё:**

1. Новый сервис `services/ingestor-<name>/` по образцу
   `ingestor-slack`: `client.py` (только транспорт: ключи, ретраи, пагинация,
   свой `*AuthError` на отказ в доступе), `mapper.py` (чистая функция
   «полезная нагрузка → спецификация события», без сети и БД), `store.py`
   (только состояние обхода + тонкий `save_events()`), `poller.py` (курсор и
   `poll_forever()`).
2. Строка курсора в `shared/vera_shared/db/models_sources.py` + миграция.
3. Тесты: маппер отдельно (чистая логика), обход — на `sqlite_db`.

**Из ядра, не переписывать:** `insert_events()` вместо своего дедупа,
`sync_author_entities()` вместо своего «автор → сущность», `poll_forever()`
вместо своего `while True`.

**Обязательные правки в общих файлах** (ничто о них не напомнит):

4. `shared/vera_shared/ingest/authorship.py` — строка в `AUTHOR_RESOLVERS`.
   **Пропустишь — весь входящий поток источника повиснет на владельце**, тихо.
5. `infra/docker-compose.yml` — блок сервиса. Переменные объявлять со значением
   по умолчанию (`${VAR:-}`), а не как обязательные: `${VAR:?}` уронил бы весь
   `compose up`, то есть всю Веру, из-за одного отсутствующего ключа.
6. `vera3/scripts/ci_install.sh` — `pip install -e` (единственный список
   зависимостей CI; `PYTHONPATH` у тестов задаёт `tests/unit/conftest.py`). Забудешь — тесты источника не запустятся, а гейт покрытия при
   этом пройдёт.
7. `docs/sources.md` (этот файл), `architecture.md`, `domain-model.md`.
   Новые переменные окружения и таблицы источника docs-гейт без упоминания
   в доке не пропустит (`docs/README.md`, «Docs gate»).

**Контракт события:** `author_role` + `author_label` в metadata и префикс
`Author:` первой строкой `content_text` (см. «Authorship contract» выше);
`source_event_id`, уникальный в пределах источника; `occurred_at` наивным UTC.

### Дашборд: состояние и кнопки

Подключён источник или нет — отвечает `dashboard/source_state.py`, читая его
таблицу доступа (`gmail_accounts`, `telegram_sessions`,
`slack_auth`). Раньше подпись кнопки выбиралась по числу
событий, и это врало дважды: Instagram (приём с тех пор удалён) с 353 событиями и мёртвой сессией
предлагал «Переподключить», как будто всё в порядке, а свежеподключённый Slack
— «Подключить», как будто ещё нет. **Число событий говорит про историю, а не
про доступ**, и на странице это теперь два разных столбца: «подключение» и
«поток».

**Сломанный источник не роняет страницу.** Поймано вживую: `trello_boards`
никогда не накатывали на прод, и запрос к ней уронил всю страницу из
четырнадцати источников пятисоткой. Теперь сбой одного провайдера — и
состояния, и разбивок — превращается в читаемую строку («таблица не создана —
миграция не накатана»), а остальные источники видны. Иначе одна ненакатанная
миграция прячет состояние всех.

Кнопка называет то, что произойдёт: подключён → **Отключить**, нет →
**Подключить**. Отключение — общий маршрут `/api/sources/{key}/disconnect`
(`dashboard/source_actions.py`) с обязательным подтверждением: GET показывает,
что именно погаснет, POST гасит. Гасится **строка**, а не секрет и не события —
поэтому шаг обратим, и на подтверждении это сказано прямо.

### Дашборд: источник появляется сам

Чтобы новый источник появился в «Коннекторах» пульта, хватит одной записи в
`dashboard/source_registry.py` — `CATALOG`: ключ, название, как получаем
данные, порог свежести, ссылка на подключение.

- Источник, которого нет в каталоге, но события от него в базе есть, всё равно
  показывается строкой: скрыть его — значит соврать про содержимое мозга. Такая
  строка и есть сигнал «пора добавить запись».

### Veranda payment mailbox

Configure the exact payment alias in `VERANDA_PAYMENT_MAILBOX` on the host and for
manual finance or Gmail backfills. Keep the plus tag. Matching uses the connector
account and address headers, never the subject or body. The mailbox receiving
forwarded mail keeps its other messages. Project mail stays in Veranda and is
excluded from personal financial analysis.

The inbox predicate `veranda_mail` uses `is_veranda_mail`. Finance and project
classification share `veranda_mail_pattern`. For PostgreSQL, `veranda_mail_sql`
binds this pattern as a query parameter. An empty setting disables alias matching.
