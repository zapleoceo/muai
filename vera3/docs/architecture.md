# Architecture

## Services

```
  ┌──── Python ingestors ────────────┐   ┌── through gateway ───────────────┐
  │ ingestor-telegram (userbot+tools)│   │ ingestor-whatsapp, ingestor-zalo │
  │ ingestor-gmail    (OAuth polling)│   │ bot-telegram (vera_chat), dot,   │
  │ ingestor-slack    (Web API poll) │   │ claude_chat, listener (voice)    │
  └───────────────┬──────────────────┘   └───────────────┬──────────────────┘
                  │ vera_shared.ingest                   │ POST /event/<source>,
                  │ .insert_events()                     │ /v1/claude/session, /v1/voice/session …
                  │ (straight into Postgres)             ▼
                  │                              ┌───────────────┐
                  │                              │    gateway    │
                  │                              └───────┬───────┘
                  ▼                                      ▼
  ┌────────────────────── events (Postgres + pgvector) ──────────────────────┐
  └──────────────────────────────────┬───────────────────────────────────────┘
                                     │
          media_pending ──► media-worker (vision/ASR) ──► pending
                           │
                  triage queue (FOR UPDATE SKIP LOCKED)
                           │
                           ▼
                  ┌─────────────────┐    ┌─── brain-search ────┐
                  │  brain-triage   │    │  ReAct agent loop   │
                  │  (LLM classify) │    │  + embedding search │
                  └────────┬────────┘    └──────────┬──────────┘
                           │                       │
                           └──────► AIbroker ◄─────┘
                                    │
                                    └─► free + paid LLM providers
                                        (cerebras/groq/gemini/anthropic/…)
                           │
                           ▼
              ┌─────────── bot-telegram ───────────┐
              │  @Dimondra_Ai_Bot — owner-only DM  │
              └────────────────────────────────────┘
              ┌─────────── dashboard ──────────────┐
              │  /events /sources /settings /search  │
              └────────────────────────────────────┘
```

## Containers (vera3)

| Container | Purpose |
|---|---|
| `vera3-postgres` | All state. pgvector 0.8.2: embeddings as `halfvec(1024)` (migration 030) as the only vector column (the legacy JSONB column was dropped by migrations 038/039); ANN via HNSW over binary quantization, rerank by halfvec (see `brain.md`). Long events (>4000 chars) also get chunk vectors in `event_chunk_embeddings` (migration 032, same index shape); search takes the best of event and chunk similarity per event. |
| `vera3-gateway` | 127.0.0.1:8001. Ingest for senders without their own DB access. Auth depends on the route (`gateway/auth.py`): `POST /event/<source>` (WhatsApp, Zalo, `vera_chat` from the bot, `dot`, webhooks), `POST /v1/claude/session` (Claude Code sessions, source `claude_chat`), `/v1/memory/remember` and the device admin routes `/v1/location/devices*`, `/v1/location/purge` take only `X-Internal-Secret`. Listener routes (`LISTENER_ROUTES`): `POST /v1/voice/session`, `/v1/voice/command`, `/v1/voice/status` take the listener key `Authorization: Bearer` (`VOICE_LISTENER_TOKEN`, `check_listener_key`) and, with no `Authorization` header, fall back to `X-Internal-Secret`; a wrong Bearer is 401. `PUT /v1/voice/command/{id}/audio` takes only the listener key (`check_voice_listener_token`; unset on the server — 503). `POST /v1/location/owntracks` takes neither: Basic auth per device (login = `device_id`, password = device token, only its sha256 in the DB), 401 for unknown/revoked, 403 while collection is off (`gateway/locations.py`). Telegram, Gmail and Slack ingestors do **not** use the gateway — they write through `vera_shared.ingest.insert_events()` (`sources.md`) |
| `vera3-mcp-hub` | MCP hub on 127.0.0.1:8008, public as `https://dima.veranda.my/hub/mcp`: one endpoint for agents, upstream MCP servers grouped by project, per-agent tokens and grants, admin at dashboard `/hub` (`mcp-hub.md`) |
| `vera3-mcp` | MCP server on 127.0.0.1:8007, public as `https://dima.veranda.my/mcp` (`mcp-claude.md`); also the agent room (`agent-room.md`) and office intake `/office/v1` (`office-intake.md`) |
| `vera3-brain-triage-N` | Scalable workers: `deploy.replicas: ${BRAIN_TRIAGE_REPLICAS:-2}` in compose. SELECT FOR UPDATE SKIP LOCKED → atomic claim. |
| `vera3-brain-search` | FastAPI `/search` on 127.0.0.1:8002 — ReAct agent loop, calls AIbroker. |
| `vera3-media-worker` | Takes Telegram and WhatsApp events in `media_pending`, recognizes photo/voice through the broker, returns them to `pending` (`media-worker.md`); also reads WhatsApp media through the `wa_control` socket |
| `vera3-bot-telegram` | aiogram polling — DM to owner; плюс воркер голосовых поручений: забирает `voice_command_queue` и пишет владельцу первым (см. `api.md`, «Ответ на голосовое поручение») |
| `vera3-ingestor-telegram` | Telethon userbot + FastAPI tools server on :8000 |
| `vera3-ingestor-gmail` | OAuth refresh + Gmail API polling |
| `vera3-ingestor-slack` | Slack: сообщения каналов, личек и тредов (треды опрашиваются отдельно — history их не отдаёт) |
| `vera3-ingestor-whatsapp` | Личный WhatsApp на Baileys (Node): реплики в `POST /event/whatsapp`, статус в `POST /event/whatsapp/status` (`owner-inbox.md`) |
| `vera3-ingestor-zalo` | Личный Zalo через zca-js: приём и отправка по проверенной карточке (`zalo-personal.md`). Без входа владельца по QR бездействует |
| `vera3-dashboard` | Пульт on 127.0.0.1:8003 |
| `vera3-dispatcher` | Сервер-диспетчер (`server-dispatcher.md`). Профиль `dispatcher`, без него не стартует; `DISPATCHER_MODE=off` по умолчанию |
| `vera3-finance` | Синхронизация Mono и Bybit вне пульта (`finance-store.md`). Профиль `finance`, без него не стартует |
| `vera3-prune` | hourly `image prune -f` (dangling only) and `prune/old_copies.sh` (foreign repos only from its manifest, empty now; 2 copies, `prune/retention.sh`), every 24th pass `builder prune --filter until=72h`. Never `system prune -a` — the daemon is shared with aibroker/stepan2 and `-a` would delete their tagged images |

## Dashboard modules

`services/dashboard/src/dashboard/` follows one `APIRouter`-per-feature
file (was a single 1181-line `app.py` until 2026-07-11 — split to match
this project's own "~200 lines, one responsibility per file" convention):

| Module | Owns |
|---|---|
| `render.py` | Shared HTML chrome of the service pages — `esc()`, `_render()`, favicon constants, `local_dt`, `initials_avatar_svg` and the auth-gate shortcuts (`owner_or_redirect`/`owner_or_blank_401`/`owner_or_auth_error`) |
| `auth_routes.py` | `/login`, `/api/tg_login`, `/api/logout`, `/healthz` |
| `events_service.py` | `events_filter` — WHERE только из фиксированных фрагментов, всё пользовательское уходит в параметры (ILIKE с экранированием `%`/`_`, курсор `(occurred_at, id)`); `load_events_page` → `EventsPage` (строки, `has_more` по лишней строке, `timed_out`); `load_event_card` — строка события плюс участники, которых граф уже знает (адрес gmail, автор по telegram id) |
| `events_repo.py` | SQL «Входящего»: `fetch_event_page` (текстовый поиск ограничен `statement_timeout` 5с на Postgres; таймаут — `None`, а не 500) и `get_event_card_row` |
| `events_view.py` | Постраничный курсор событий: `cursor_of`, `parse_cursor` |
| `ui/` | Тема служебных страниц (вход, подключение источников, `/office/*`) без внешнего CSS-фреймворка: `ui/css_base.py` (токены, сброс, типографика, навигация), `ui/css_controls.py` (кнопки, поля, карточки, таблицы, `dialog.dlg`), `ui/js_core.py` (подтверждение формы с `data-confirm`), `ui/tz.py` (`<time data-utc>` в поясе браузера), `ui/components.py`, `ui/shell.py` (`page`, `standalone_html`, `nav`), `ui/theme.py` (версия статики) |
| `source_registry.py` | Каталог источников данными: ключ, название, как получаем, порог свежести, ссылка на подключение. |
| `event_text.py` | `parse_content` / `describe` / `clean_name` / `one_line` / `snippet_of` — `content_text` → заголовок + тело → «кто, где, что» |
| `event_view.py` | `mail_addresses` — адреса из From/To/Cc события |
| `people_undo.py` | Отмена последней правки людей. `remember_edit` выдаёт подписанную cookie на пять минут, `matches_edit` сверяет время, маршрут и весь набор записей. После отмены `forget_edit` удаляет cookie. |
| `csrf.py` | `same_origin_or_403`, `owner_gate`, `owner_post_gate` — ворота правок |
| `ui/icons.py` | `source_icon` — единый набор линейных SVG-значков источников (неизвестный источник — нейтральная точка) |
| `manual_roles_ui.py` | Подписи ролей диалога «Указать связь» (`ROLE_TEXT`); ключи — `vera_shared.graph.manual_roles` |
| `tasks_service.py` / `tasks_repo.py` | Чтение и действия по задачам комнаты для пульта и `/office/hourly` |
| `tasks_owner_routes.py` | POST-действия владельца над задачей для `/office/hourly` и ручное восстановление (`recover`, `start`) |
| `console/legacy_pages.py` | `RetiredPages`: закладки удалённых страниц → разделы пульта (303), таблица — `office-panel.md` |
| `assets_routes.py` | `/ui/vera.css`, `/ui/vera.js` — статика темы с хэшем в адресе |
| `search_view.py` | `headline` — человеческая строка источника под ответом поиска |
| `slack_connect.py` | `/api/slack/start` — ввод user-токена Slack, проверка через `auth.test` ДО сохранения, шифрование в `slack_auth` |
| `source_state.py` | Подключён источник или нет — из его таблицы доступа, а НЕ из числа событий. `state_of()`, `disconnect()`, `can_disconnect()` |
| `source_actions.py` | `/api/sources/{key}/disconnect` — один общий маршрут отключения на все источники: подтверждение (GET) и гашение строки (POST) |

Правила вёрстки дашборда (общие для всех страниц): цвета только токенами
`--vera-*` / `--accent`, `--surface`… из `ui/css_base.py` — разовых `#rrggbb` в разметке страниц
нет; меню переносится по строкам (≥375 px); подвал с часовым
поясом один на страницу (`#tz-note`, `.tz-note`, мелкий) и пишется скриптом один
раз. Опасные кнопки: `.danger` — контурная (одиночное «Отключить»),
`.danger-solid` — залитая, только для массовых действий, и они обязаны нести
`data-confirm`. Страница подтверждения отключения (`source_actions`) тоже в теме
и экранирует всё, что пришло из БД.

Функции этого слоя, чтобы не искать глазами: каталог — `resolve_source()` и
`unlisted()` (источник без записи в каталоге всё равно показывается строкой);
подключение Slack — `verify()`, затем `save_token()`. На стороне ингестора токен достаёт `load_token()`, а
`mark_ok()` / `mark_dead()` пишут в `SlackAuthRow`, живой он или отозван.
| `gmail_accounts_repo.py` | `list_gmail_poll_status()` - email и `last_polled_at` Gmail-ящиков для «Хода разбора» |
| `entities_routes.py` | `POST /entities/roster-sync`: молчуны проектных групп → граф |
| `roster_sync.py` | `start_roster_sync`: команда юзерботу опросить группы, общая для старого адреса и пульта; юзербот не ответил или отказал — `RosterSyncUnavailable`, опрос не запущен |
| `duplicates_repo.py` | `load_queue` → `QueueItem`, `pair_dossiers`: очередь проверки дублей (предложения Веры + точные совпадения email/@username), досье пары. SQL остаётся в `vera_shared.graph` |
| `gmail_oauth_service.py` / `gmail_oauth_repo.py` | Gmail re-connect без HTTP: `gmail_oauth_configured`, `gmail_scopes`, `complete_gmail_oauth` (code → refresh-токен → email) возвращает `GmailOAuthOutcome` с видом исхода (`exchange_failed`, `no_refresh_token`, `no_gmail_scope`, `userinfo_failed`, `google_unavailable`, `wrong_mailbox`, `work_mailbox`, `superseded`, `connected`); токен без нужного Gmail-scope не сохраняется, `gmail_scope_for` выбирает право по ящику. SQL — `save_gmail_refresh_token` (токен и его право вместе, снять `needs_reauth`), `load_gmail_mailbox`, `list_gmail_mailboxes`. Маршрут `gmail_oauth.py` принимает ответ через `google_consent` (сессия, PKCE, одноразовый `state`: класс `Consent`, `forget_consent`) и рисует страницу по исходу |
| `gmail_oauth.py`, `telegram_login.py` | OAuth/login flows — the pattern the above split follows. `telegram_login.py` re-auths the userbot StringSession when a revoked session crash-loops the ingestor: `telegram_start_form` (GET `/api/telegram/start`) shows the phone form, `telegram_start` (POST) sends the code, `telegram_verify` (POST `/api/telegram/verify`) takes the code and — if cloud 2FA is on — the password, then saves the new encrypted session |
| `stats.py` | Cached (TTL 60s) DB aggregation feeding the console progress screen. Темп распознавания берётся из `usage_log` как `COUNT(*) FILTER (WHERE workflow='media_vision' AND success …)`. Колонка именно `success` (boolean): у Веры своя `usage_log`, а у брокера — своя, и там на этом месте текстовый `status`. Перепутанная схема ловится только интеграционным тестом на живом Postgres (`tests/integration/test_postgres_sql.py`), потому что весь этот SQL на SQLite не исполняется |
| `auth.py` | Telegram Login Widget verification + signed session cookies |
| `background.py`, `loops.py`, `loops_owner.py`, `pult_worker.py` | Фоновые циклы: список, отметки и остановка, один владелец по замку в базе, отдельная служба `vera3-pult-worker` (`pult-worker.md`) |
| `reader.py` | Тяжёлые чтения стола в отдельной службе `vera3-dashboard-reader` (`pult-reader.md`) |
| `app.py` | Just `FastAPI()` + `lifespan` + favicon routes + `include_router()` for all of the above |

### Timezone display

All DB datetime columns are **naive UTC**. Application code writes them via
`vera_shared.timeutil.utc_naive_now()`; `received_at`/`created_at` use
`server_default=func.now()`.

That helper exists because "now" was spelled `datetime.utcnow()` in 53
places, and it is deprecated as of Python 3.12 (which this project targets)
and scheduled for removal. The literal replacement,
`datetime.now(UTC).replace(tzinfo=None)`, is three calls on one line that
drift the moment someone copies it — drop the `.replace()` and an aware
datetime lands in a naive column, which is silent on a UTC host and wrong
everywhere else. CI enforces the ban with ruff `DTZ003`; a test also greps
the tree, because the one occurrence that mattered most was passed as a
*callable* (`default_factory=datetime.utcnow`) and neither a `utcnow()` grep
nor `DTZ003` can see that form.

The dashboard
never `strftime`s a wall-clock time straight into HTML — every displayed
timestamp goes through `render.local_dt(…, fmt)`, which emits
`<time data-utc="…Z" data-fmt="…">UTC-fallback</time>`. A small script in the
page footer (`_TZ_SCRIPT`) rewrites every such element into the **viewer's
browser timezone** on load and after each HTMX swap, and a footer note shows
the detected zone. The UTC text remains as a no-JS fallback and as the `title`
tooltip. Relative displays ("N мин назад", freshness pills) are UTC−UTC deltas
and are timezone-independent, so they are left as-is. Not covered: dates the
LLM echoes inside a search `answer` (generated server-side from UTC context,
no per-viewer zone available) and the fixed-UTC+7 month labels in
`brain-search/reports.py`.

## Event lifecycle

1. The event reaches `events` one of two ways: Telegram, Gmail and Slack
   ingestors call `vera_shared.ingest.insert_events()` straight into
   Postgres; everyone else goes through the gateway: `/event/<source>` and
   `/v1/claude/session` with `X-Internal-Secret`, the listener's
   `/v1/voice/session` and `/v1/voice/command` with the listener key
   (`Bearer`) or, without it, `X-Internal-Secret` (see the gateway row
   above).
2. Both paths dedupe atomically by `(source, source_event_id)`
   (`ON CONFLICT DO NOTHING`). One exception: a Claude Code session is one
   event per session (`session:<id>`), and a resend with more turns (or
   over an empty summary of an earlier pass) **updates** that event and returns it to `pending`
   (`claude_session_repo.upsert_session_event`, `claude-ingestor.md`); a
   resend with nothing new answers `unchanged`. The gateway writes
   `pending` (`gateway/events_service.py:26`); the Telegram ingestor writes
   `media_pending` when a photo/voice needs recognition
   (`ingestor_telegram/message_save.py`, `save_message()`), and media-worker moves it to
   `pending` after recognition (`media_worker/repository.py`).
3. `brain-triage` claims a batch (`UPDATE … FOR UPDATE SKIP LOCKED RETURNING`).
4. For each event: build prompt → `chat_async()` submit+poll AIbroker
   `chat:fast` (`/v1/jobs`, see `llm-broker.md`) → parse JSON metadata
   (importance, topics, people, signals) → update row to `done`.
5. Embedding worker (same loop): one Voyage call per batch → row in the
   separate `event_embeddings` table (migration 011 — `events` itself has
   no embedding column anymore).
6. `brain-search` queries events via FTS + vector similarity on demand.

### `events.triage_status`

| Status | Who sets it | Next |
|---|---|---|
| `media_pending` | Telegram ingestor, media waits for recognition | media-worker → `pending` |
| `pending` | gateway, ingestors, media-worker, retry release | brain-triage claims → `processing` |
| `processing` | brain-triage claim (`brain_triage/claim.py`) | `done` or `error`; the watchdog returns stuck rows to `pending` (`background_loops.py`) |
| `done` | brain-triage (`worker.py`); empty text is closed as `done` (`retry_loop.py`) | — |
| `error` | brain-triage on a failed call (`worker.py`) | retry with backoff → `pending`, after the limit `dead` (`retry_loop.py`) |
| `dead` | retry limit reached (`retry_loop.py`) | a recent `dead` row gets one more try a day later (`retry_loop.py`, `_RELEASE_DEAD`) |
| `hidden` | owner hides an event (`vera_shared/events/visibility.py`, `events/edit.py`); no worker takes it | unhide → the previous status |
| `superseded` | memory semantic dedup: `vera_shared/memory/remember.py` (`_insert`) writes a new fact this way when a similar fact exists but could not be updated; `triage_metadata.superseded_by` points to it (`domain-model.md`, `memory-entry.md`). No worker takes it; search and exact dedup skip it (`memory/store.py`, `SKIPPED_STATUSES`) | — |

The comment next to `EventRow.triage_status` in `vera_shared/db/models.py`
lists only four of them; this table is the full list.

## Triage queue scaling

`UPDATE … FOR UPDATE SKIP LOCKED` makes N workers race-safe. Default is
`BRAIN_TRIAGE_REPLICAS=2` × `TRIAGE_CONCURRENCY=10`
(`infra/docker-compose.yml`: `replicas: ${BRAIN_TRIAGE_REPLICAS:-2}`,
`TRIAGE_CONCURRENCY: ${TRIAGE_CONCURRENCY:-10}`; see `brain.md` for the
tuning history). Override per-deploy via `.env` or
`docker compose up -d --scale brain-triage=N`. `events` needs a partial
index for every `triage_status` the claim query filters on (`pending`,
`processing`, `error`) — see `brain.md`'s `ix_events_pending_claim` note
for what happens without one.

## brain-triage modules

`services/brain-triage/src/brain_triage/` (was an 820-line `worker.py`
until 2026-07-11 — split for the same reason as the dashboard above):

| Module | Owns |
|---|---|
| `config.py` | Env-configurable tuning constants (poll/batch/concurrency/pace, group-batch size/char cap, canonical chat_id SQL fragment) |
| `prompts.py` | Single-event + group-batch prompts as two messages: rules in the system message, events as JSON data in a randomly labelled block in the user message (see brain.md, «Инструкция и данные раздельно»); `build_single_prompt()` adds the microphone project note for `voice`, `build_batch_prompt()` builds groups; the project enum is built from `vera_shared.projects.rules.PROJECTS`; `personalize()` puts the owner's private values from the database into the generic text |
| `owner_context.py` | `OwnerContext`, `load_owner_context()` — the owner's family, job and contacts for the triage prompt, kept in `console_studio_items` (`triage_owner`/`context`); without a good record it alerts DOT and Duet and triage uses the generic text (see brain.md, «Личный контекст разбора в базе») |
| `schemas.py` | `TRIAGE_JSON_SCHEMA` / `TRIAGE_BATCH_JSON_SCHEMA` (strict json_schema defs) |
| `postprocess.py` | `NATURE_BY_SOURCE`/`PROJECT_VOCAB`/`postprocess_triage()` — validates the LLM's output against the closed vocab. `PROJECT_VOCAB` is `vera_shared.projects.rules.VALID_PROJECTS` (one project vocabulary for triage, search and the voice route); the project is normalised with `project_key()`. The model's `ready_subtype` is dropped - nothing read it, the `events.ready_subtype` column stays NULL |
| `claim.py` | `_claim_batch()` (the `FOR UPDATE SKIP LOCKED` query), `chat_kind()`, group-batch chunking |
| `triage_calls.py` | `triage_one()`/`triage_group_batch()` — the actual broker calls; raise on failure, don't catch |
| `concurrency.py` | Semaphore-bounded wrappers normalizing single/group results to one shape |
| `project_override.py` | `apply_project_override()` — the deterministic `project_membership` fixup (own transaction, see domain-model.md) |
| `background_loops.py` | Watchdog (recover stuck `processing`) + retry-with-backoff (recover `error` → `dead`); `start_background_loops()` starts both, `track()` keeps every fire-and-forget task under a strong reference |
| `heartbeat.py` | `beat()` / `is_alive()` / `seconds_since_beat()` — file-based liveness for the container `HEALTHCHECK`. `main_loop()` beats at the top of every iteration, so "alive" means "the loop is turning", including while the queue is empty or the circuit is open |
| `result_write.py` | `write_results()` — the triage-status write of one pass: one transaction, a savepoint per event, values through `storable_values()`, returns `Written` (counters, accepted and done ids, embeddings to write); see brain.md, «One bad row does not cost the batch» |
| `worker.py` | `process_pending()` orchestration (claim → embed → dispatch → write, three deliberately-separate transactions) + `main_loop()` |

## brain-search: модули

`app.py` держал 530 строк и сразу всё: роутинг, свою копию проверки
секрета, семь pydantic-моделей, ШЕСТЬ почти одинаковых `SELECT … FROM
events LEFT JOIN event_embeddings`, скоринг, кэш самоописания со своим SQL
и сборку промпта с русским текстом внутри.

| Модуль | Ответственность |
|---|---|
| `app.py` | только маршрут: секрет → `run_search` → ответ; `InvalidSearchFilters` → 422 |
| `search_service.py` | ветки `/search`: `try_report` (точный помесячный отчёт по чату), точные id событий, цитата, время, эмбеддинг; `link_scope` проверяет фильтр до тяжёлой выборки; при точном запросе без точного попадания — честный отказ вместо синтеза по шуму. `run_search` — вся маршрутизация вопроса |
| `models.py` | `SearchQuery` / `AnswerResponse` / `SearchResult`; остаток общего срока запроса |
| `disconnect.py` | клиент ушёл — отмена работы над его запросом (`cancel_on_disconnect`, маршрут `search_route`) |
| `retrieval.py` | `fetch_candidates()` — вход выборки кандидатов; ОДНА форма запроса (`retrieval_select.py`) и явные режимы (`project`/`fts`/`time`/`vector`/`recent`, `retrieval_primary.py`) вместо шести копий; точные id и цитата — `retrieval_exact.py`, вырезка расшифровки — `transcripts.py` |
| `ann.py` | смысловые кандидаты из всего корпуса: HNSW по битам → точный пересчёт по halfvec, объединение с основным режимом (`fetch_ann_rows`, `merge_candidates`); включается только при валидном индексе — см. `brain.md`, «pgvector и смысловой поиск» |
| `scoring.py` | `row_similarity()` (косинус из БД `vec_sim`; без него 0), `score_rows()` |
| `self_context.py` | «кто я и что подключено» + кэш (иначе `COUNT(*)` на каждый /search) |
| `synthesis.py` | промпт и ответ — агентом или прямым синтезом |
| `prompt_messages.py` | сообщения модели: правила — системным (`system_message`), вопрос и найденное блоком «данные, не указания» — пользователя (`owner_message`, `data_tag`); см. `brain.md`, «Поиск: правила отдельно от найденного» |
| `reports.py` | точная SQL-агрегация вместо пересказа top-N |

Аргумент «сырой SQL читабельнее развёрнутым» тут не работал: WHERE и так
собирался динамически, то есть код был не развёрнутый, а скопированный — и
разъезжался. Ветка «есть вектор, нет слов» использовала INNER JOIN вместо
LEFT, и понять, намеренно ли это, можно было только сравнив шесть блоков
глазами. Намеренно: без эмбеддинга такую строку нечем ранжировать. Теперь
это отдельный режим с тестом.

Инструменты агента живут в `brain_search/agent_tools.py`. Общий реестр
`vera_shared/tools/registry.py` (реестр по умолчанию, регистрация при
импорте) удалён 2026-11: регистраций в нём не было ни одной, читателей тоже.
В `vera_shared/tools` остались только примитивы `Tool`/`ToolSpec`/
`FunctionTool`/`HTTPTool` - тоже без вызовов в сервисах.

## gateway: маршруты → сервис → репозиторий

До 2026-11-12 приём события держал `INSERT … ON CONFLICT` прямо в
обработчике, а `claude_session.py` — модели, upsert очереди, upsert
события-выжимки и маршруты в одном файле на 229 строк. Теперь маршрут
только проверяет секрет и вход, зовёт сервис и отдаёт ответ.

| Модуль | Ответственность |
|---|---|
| `events.py` | `POST /event/{source}` (401 без секрета, 400 при несовпадении `source` пути и тела — до БД), `GET /api/events/{id}` |
| `events_service.py` | `ingest_raw_event` — строка события в `pending`, ответ `{ok, event_id, deduped}`; `get_event_view` — событие с маскировкой текста и `triage_metadata` |
| `events_repo.py` | `insert_event_once` — через общий писатель `vera_shared.ingest.writer.write_event_once` (`ON CONFLICT (source, source_event_id) DO NOTHING RETURNING id`, при конфликте подбирает id существующей строки в той же сессии); `get_event_row`; `store_connector_presence` — строка присутствия коннектора (`whatsapp`, `listener`) |
| `claude_session.py` | `POST /v1/claude/session` (202 — в очереди, 200 + `unchanged` — уже осмыслена), `GET /v1/claude/session/{id}` (404 — не присылалась) |
| `claude_session_models.py` | `Turn` (вырезает `\u0000`), `ClaudeSession`, `ClaudeSessionAccepted`, `ClaudeSessionStatus` |
| `claude_session_service.py` | `queue_session`, `session_status`, `store_summary` (выжимка → одно событие на сессию), `body_text`, `naive` |
| `claude_session_repo.py` | `enqueue_session` (повтор не возвращает в очередь, пока `done_turns` не меньше присланного), `get_queued_session`, `upsert_session_event` (через `write_event` общего писателя; перезапись только если реплик прибавилось или прошлый заход был пустышкой) |

## ingestor-telegram: tools-server

`tools_http.py` был 357 строк: маршруты, разбор диалогов/участников/истории,
скачивание медиа и JSON-Schema инструментов в одном файле. Сравнение
`X-Internal-Secret` шло через `!=` — теперь через общий
`vera_shared.auth.internal_secret_ok` (постоянное по времени, fail-closed).

| Модуль | Ответственность |
|---|---|
| `tools_http.py` | `build_app` — только маршруты `/tools/*`, `/media/download`, `/actions/send_message`, `/tools/sync_project_rosters` и проверка секрета |
| `chat_tools.py` | `resolve_chat` (@username, id или подстрока названия), `entity_summary`, `list_dialogs`, `get_chat_info`, `get_participants`, `get_dialog_history`, `find_user`; ошибки Telegram отдаются агенту как `{"error": …}`, а не 500 |
| `media_payload.py` | `media_payload` — медиа → base64 + mime для media-worker'а (лимит размера и времени — `media_download.py`), `media_mime` |
| `tools_specs.py` | `TOOL_SPECS` для `GET /tools/spec`; `/actions/send_message` туда не входит |

## DB connection pool sizing

`vera_shared/db/engine._pool_kwargs()` — every service's Postgres pool is
`pool_size=3, max_overflow=7` by default (env: `DB_POOL_SIZE`,
`DB_MAX_OVERFLOW`), down from a flat `pool_size=10, max_overflow=20`.
~13 services × 10 idle connections was ~57 idle Postgres connections
sitting in swap on the host; a service that genuinely needs more can
override via env without touching code. Split into its own function so
it's unit-testable (`tests/unit/test_db_engine.py`) without needing a
real Postgres connection — the branch that calls it is skipped entirely
for SQLite, which is what the test suite runs on.

`pool_pre_ping` выключен: он проверял каждую выдачу, а это BEGIN, запрос и ROLLBACK, половина обменов с базой у
короткого чтения. `_ping_idle` проверяет только соединение, которое простаивало `PING_IDLE_S` (5 с) или уже закрыто.
У Пульта пул 10 + 0 вместо 3 + 7: предел тот же, но при каждом открытии экрана соединения не создаются заново.

## Сроки запросов к Postgres

Каждое соединение `init_engine` получает сроки через `server_settings` asyncpg
(`_server_settings`, `_connect_args`; на SQLite их нет). `0` снимает срок, не число — ERROR в журнал и умолчание. Все
службы получают эти переменные из `.env` через блок `x-db-limits` в `docker-compose.yml`:
сменить срок можно без выкладки кода, пересозданием контейнера.

| Настройка Postgres | Env | По умолчанию |
|---|---|---|
| `statement_timeout` | `DB_STATEMENT_TIMEOUT_S` | 30 с |
| `lock_timeout`, в том числе на `pg_advisory_xact_lock` | `DB_LOCK_TIMEOUT_S` | 10 с |
| `idle_in_transaction_session_timeout` | `DB_IDLE_IN_TRANSACTION_TIMEOUT_S` | 60 с |
| `application_name` | `DB_APPLICATION_NAME` | `vera3 <модуль>`, без аргументов запуска |

Кому законно нужно дольше, вызывает `vera_shared.db.engine.allow_longer(db, statement_s=, lock_s=,
idle_s=)` первым в своей транзакции: это `SET LOCAL`, он кончается вместе с ней. Ожидание замка
Postgres считает частью запроса, поэтому `lock_s` без `statement_s` продлевает и срок запроса.

| Где | Что дольше | Почему |
|---|---|---|
| `graph/pair_stats.refresh_pair_stats` | запрос 120 с | пересборка таблицы целиком |
| `links/context_data.chat_authors` | запрос 120 с | авторы чатов за всю историю |
| `graph/merge_links` | запрос 120 с | перенос десятков тысяч связей одной правкой |
| `links/index.reindex_token_report` | запрос 300 с | поиск слова по тексту всех событий |
| `money/backfill.run`, `vera_shared/media_requeue_rows`, `scripts/{backfill_chunks,reembed_voyage4,reindex_rels}.py`, счёт и перебор в `backfill_pgvector.py` | запрос 300 с | дозаполнение и полные проходы |
| `sync_projects` (`BULK_STATEMENT_S`, `BULK_LOCK_S`) | запрос 1800 с, замок 120 с | массовая правка `events` |
| `console/studio_team/repo.lock_all` | замок 60 с | очередь за замком Студии |
| `finance/bybit_guard.hold` | замок `wait_s`, простой 300 с | замок держится, пока читается Bybit |
| `hub/repo_oauth.renew_grant` | замок и простой 120 с | строка заперта на время ответа чужого сервера |
| `bot_telegram/dispatcher.dispatch_one` | простой 300 с | замок прохода, работа идёт в других сессиях |
| `backfill_lock.exclusive_backfill`, `pair_roles_loop` | простой без срока | замок на весь прогон |

`backfill_pgvector.py --index` строит индекс в AUTOCOMMIT, там сроки сняты `SET` на соединение.
Поиск ставит себе сроки короче общих (`db/vectors`, `brain_search/budget`, `context/deadline`).
Полный проход `events` на проде 25.12.2026 занимал 4–8 с. Новый код не держит транзакцию
открытой во время обращения к модели или чужому серверу. Тесты: `tests/unit/test_db_engine.py`,
`tests/integration/test_db_limits_pg.py`.

`console/overview.overview` читает не больше `READ_CONCURRENCY` (3) запросов одновременно:
десять сразу занимали весь пул службы.

## Self-healing

- `vera3-monitor.sh` (cron `*/5`) — technical alerts go to the Office, the owner
  gets only what needs him (`monitor-notifications.md`). See `deploy-ops.md`.
- `vera3-prune` — docker housekeeping.
- Each service has `restart: unless-stopped`.
- `usage_log` is append-only — never lost.
