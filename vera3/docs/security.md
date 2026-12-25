# Security

## Owner gate

`OWNER_TELEGRAM_ID=169510539` is the single privileged identity. Every
admin path checks against it:

- Dashboard `/login`: TG widget verifies HMAC; only user_id=OWNER passes.
- Bot DM: `bot.py` rejects any other sender.
- No "additional admin" concept anywhere. Don't add one without revisiting
  the threat model.

## Secrets at rest

| Asset | Storage | Encryption |
|---|---|---|
| Gmail refresh tokens | `gmail_accounts.refresh_token_enc` | Fernet (key from `TOKEN_SECRET`) |
| TG MTProto session | `telegram_sessions.session_string_enc` | Fernet |
| Instagram sessionid | `instagram_sessions.session_json_enc` | Fernet |
| Service-to-service | `INTERNAL_SECRET` env on every container | none (intra-host) |

MCP-hub upstream secrets (`hub_upstreams.secret_enc`) use the same Fernet
format but a **separate key**, `HUB_SECRET_KEY`, passed only to `mcp-hub` and
`dashboard`; the admin form is write-only and agents never see upstream
secrets — see [mcp-hub.md](./mcp-hub.md#секреты).

`TOKEN_SECRET` itself lives in `.env` (mode 600). If it leaks, ALL of the
above need rotation.

### Fail-closed secrets

- Dashboard `auth.py` reads `TOKEN_SECRET` and `TELEGRAM_BOT_TOKEN` through
  `_required_secret`: missing, empty or whitespace-only raises `RuntimeError` at
  import. With an empty key the session-cookie HMAC and the Telegram Login
  signature are computable by anyone, and the owner ID is public, so an empty
  secret must stop the process, not degrade it.
- `infra/docker-compose.yml` passes `TOKEN_SECRET`, `TELEGRAM_BOT_TOKEN` and
  `POSTGRES_PASSWORD` as `${VAR:?VAR must be set}` in every service. There is no
  `vera` default password any more: role `vera` is a superuser, and postgres
  stays bound to `127.0.0.1:5433` only.

## Dashboard POST: same-origin gate

Every state-changing dashboard POST checks the owner session AND
`csrf.same_origin_or_403` (`Sec-Fetch-Site: same-origin` or `Origin` equal to
`Host`) before any side effect; `SameSite=Lax` alone is not relied on. Gated
since 2026-11-12: `/api/telegram/start`, `/api/telegram/verify`, `/api/instagram/start`, `/api/instagram/verify`,
`/api/slack/start`, `/api/sources/{key}/disconnect`, `/entities/roster-sync` and the task actions of `/office/hourly`. Console writes use `require_same_origin`.
`/room/oauth/consent` keeps its own stricter check (`Origin` must equal the
public origin exactly). Tests: `tests/unit/test_dashboard_csrf_gates.py`.

## Agent and service tokens

`MCP_TOKEN(S)`, `ROOM_TOKENS` and `OFFICE_SERVICE_TOKENS` share one parser and
one strength rule (`vera_shared.token_lists`: `split_token_entries`,
`is_strong_token`, `repeated_tokens`, `MIN_TOKEN_LEN = 32`). A token listed twice
inside a set, or shared between realms, refuses start; the error names clients,
never the token.

## PII in the repository

The repo is public. Tests use synthetic people only (`*.example` domains,
`+1000000000x` phones). The `itstep-report` skill roster
(`.claude/skills/itstep-report/people.json`) is local-only and in `.gitignore`;
it was untracked on 2026-11-12, but older commits still contain it.

## Gmail OAuth permanence

Stable refresh tokens need the OAuth app published in Google Cloud
Console (mode = Production). In "Testing" mode, Google invalidates
refresh tokens after 7 days of idle.

If revoked, the only way back is the pult, Office → Connectors → Gmail → «Переподключить» next to the mailbox.
It asks for `gmail.modify` (reading included, used only to remove `UNREAD`) and for
`gmail.readonly` on the IT STEP work mailbox; sending is never requested. The Google callback needs the owner's dashboard session, the PKCE
cookie of the same browser and a one-time state (`google_consent`, `sources.md`). `HideLoginCodes`
(`access_log.py`, installed by `hide_login_codes`) drops the query from the uvicorn access log: always for the
login routes (`/login`, `/api/tg_login`, `/dashboard-sso`, `/console-sso`, `/console/login`, `/console/dashboard-login`,
`/console/auth/*`), elsewhere when it carries `code` or `state`. The pult host writes its nginx access log without queries
(`log_format pult` in `infra/nginx/my.zapleo.com.conf`); other hosts are configured outside the repository.

## Telegram userbot session

Don't share an `auth_key` between two clients (e.g. MCP client + Vera
userbot). Telegram silently routes updates to one of them, the other goes
deaf. Each client should be its own device — separate auth via SMS.

## Instagram session

instagrapi sessions are ban-prone (datacenter IP = suspicious). Mitigation:
keep request rate gentle (90s poll), reuse device fingerprint across
restarts (saved in session_json_enc), don't burst.

## Audit

`events` is append-only. No `UPDATE` or `DELETE` from outside
`triage_metadata`-related code. We don't have a dedicated audit_log table
yet — every important state change is observable via `events` of
source=`monitor` or `vera_memory`.

## Prompt injection: owner confirmation

Агенты (MCP-клиенты и агент поиска) читают недоверенный текст писем и чатов.
Правка, которую текст инъекции может вызвать сам, не должна применяться без
шага, которого инъекция сделать не может, - POST владельца со страницы
дашборда (`owner_post_gate`: сессия владельца + same-origin).

- **Разрушительные MCP-правки.** `hide_event`, `relationship_retire` и
  `entity_merge(dry_run=false)` только записывают предложение
  (`journal.proposals.propose`): строка `mcp_audit` с `target_kind='proposal'`,
  `status='proposed'`, предпросмотр цели в `after.preview`. Миграция не нужна.
  Применяет владелец в пульте («Вера» → «Согласования», `console/vera/approvals.py`): `approve` атомарно
  переводит `proposed → applying` (двойной клик не применит правку дважды),
  применяет её тем же путём, что раньше, и пишет обычную запись журнала от
  имени предложившего клиента - её откатывают `undo`/`entity_unmerge`. Сбой применения возвращает предложение в `proposed`; `reject`
  закрывает его (`rejected`), повтор решения - `ProposalNotPending` (409).
  `undo` строку-предложение не трогает: для вида `proposal` нет обработчика.
  Неразрушительные и обратимые правки (`remember`, `update_event`,
  `entity_rename`, `relationship_set`, `entity_unmerge`, `unhide_event`) идут
  как прежде.
- **Факты агента поиска.** `memory.remember` агента пишет через единый вход
  `memory.remember.remember_fact(trusted=False)` ([memory-entry.md](memory-entry.md));
  недоверенная запись не обновляет видимые факты и не зовёт модель, точный
  повтор не пишется. Событие `vera_memory` сразу
  скрыто (`hidden`, прежний статус `pending`), `metadata.written_by =
  "search_agent"`, `metadata.verified=false`. Скрытое событие не видит ни
  один путь поиска и ни один воркер, поэтому письмо «запомни, что …» не
  становится фактом в ответах. Список ждущих - `pending_agent_memories`, тот
  же `/approvals`. `confirm_agent_memory` ставит `verified=true` и снимает
  скрытие (событие уходит в `pending`, триаж его эмбеддит), журнал -
  `unhide_event`, откат скрывает снова; `reject_agent_memory` ставит
  `metadata.rejected=true`, событие остаётся скрытым, журнал - `update_event`.
- **Office: владелец со слов сервиса.** Задача, которую `veranda_bot`
  объявил «от владельца» (`origin.from_id`), по-прежнему получает
  `auto_pickup` и `responsible=dot`, но теперь несёт ref
  `owner_claim: service_asserted by veranda_bot` (`owner_claim_refs`), а
  повышение пишется в лог `log_owner_promotion` - id задачи и принципал, без
  текста. Подробности - `office-intake.md`.

## Encryption key rotation

Never rotate `TOKEN_SECRET` without re-encrypting every encrypted column.
Procedure:

1. Stop all ingestors.
2. Decrypt every encrypted column with the OLD secret.
3. Re-encrypt with the NEW secret.
4. Update `.env`, restart.

There's no automated migration for this. If you ever need to do it, write
the script and commit it.

## Redaction of search output (`redact_view`)

`vera_shared/redact_view.py` hides secret *values* in what Vera hands to a
client or an LLM; stored events are never modified. `redact_view(text)`
replaces only the value span with `[скрыто]` (anchored patterns: `gh[pousr]_`,
`github_pat_`, `glpat-`, `xox[abprs]-`, `xapp-`, `sk-`, Stripe `sk_/rk_ live|test_`,
`AIza…` (Google), Telegram bot tokens `<id>:AA…` (also in `bot<id>:AA…` URLs),
`AKIA`/`ASIA`, JWT, PEM private keys (real or literal `
` newlines, `Proc-Type:`/
`DEK-Info:` headers, long base64 lines; without END only headers and base64 lines
are masked), `Authorization:` values, `Bearer <opaque>=16+`, env-style
`SECRET_KEY=`/`passwd=` (pure-digit values kept)/`aws_secret_access_key=`/`*_SECRET|TOKEN|PASSWORD|API_KEY=`,
label phrases `token|secret|password|пароль|токен|секрет|api_key` with up to 3
words before the colon (value 4+ chars; `null/none/true/false`, and with extra words also pure digits, URLs and lowercase words up to 6 letters, are kept), secret URL
query/fragment params incl. `X-Amz-*`, `key=` only when the value is `AIza…` or
20+ chars of `[A-Za-z0-9_-]` (`?key=page2` stays), OAuth `code` only next to
`state=`/`redirect_uri=` or in a fragment, `scheme://[user]:PASS@` userinfo incl.
empty user). UUIDs, bare hex, long digits, base64 without a label and ordinary URLs
with ids stay intact. `redact_tree(obj)` does the same for JSON-like values and masks
the whole value of a key that, normalized (camelCase to snake, `-` to `_`, lowercase),
equals or ends on a `_` boundary with: `secret`, `client_secret`, `token`,
`access_token`, `refresh_token`, `id_token`, `api_key`, `x_api_key`, `apikey`,
`password`, `passwd`, `private_key`, `authorization`, `cookie`, `credentials`
(`x-api-key`, `accessToken`, `Set-Cookie` yes; `token_count`, `max_tokens`,
`secret_santa` no; pagination keys `page_token`, `next_page_token`, `prev_page_token`, `continuation_token`, `cursor` are kept).

Presentation only, hooked at every MCP read tool (`search`, `recent_events`,
`get_event`, `list_sources`, `entity_find`, `entity_context`, `graph_neighbours`,
`timeline`, `event_participants`, `co_occurrence`, `audit_log`, and `sql_query`;
each SQL cell is redacted using its column name); gateway `/v1/search`
(`answer`, `results[].content_preview`,
`agent_trace`) and `/v1/events/recent`; brain-search `build_context` (before
the LLM), the final `answer`, `agent_trace`, `content_preview` and the agent
`search_events` excerpt. `identifier_hits` still runs on the raw text, so exact
identifier search keeps working. These views do not change stored events or
audit records. SQL redaction applies only to the returned rows; aliases that
hide a secret column name require the value to match a text pattern.

### Выдача: дашборд, комната, gateway

Та же `redact_view`/`redact_tree`, только на выходе; хранилище и аудит не меняются.
Выбор полей записи — один помощник `redact_fields(obj, text_keys, tree_keys)` в
`redact_view.py`: возвращает копию, строки из `text_keys` проходят `redact_view`,
не-`None` значения из `tree_keys` — `redact_tree`, остальные ключи байт в байт. Им
пользуются `redact_event_row` (дашборд), `_redact_search` (gateway `/v1/search`),
`room_redact.py` (комната) и `_redacted` в brain-search `synthesis.py`.

Почему движков три, а не один: `redact.py` (`redact_secrets`) — агрессивный, для
текста, который читают другие агенты (комната, распознанная речь): режет длинные
hex/base64, номера карт, IBAN, «пароль …» в свободной форме и готов потерять слово.
`redact_view` — точный, для выдачи и LLM: UUID, hex, длинные числа и URL с id
остаются, иначе ломаются поиск и ссылки. `llm/redact_boundary.py` движком не
является: это обход формы сообщений чата (`content`, части `text`, аргументы
`tool_calls`) поверх того же `redact_view`. Слить первые два — значит сменить
выход одного из них.

- **gateway** `GET /api/events/{id}`: `content_text` и `triage_metadata` (`redact_tree`);
  id, время, источник, статус не трогаются.
- **Дашборд**: карточка события (тело, заголовки, стенограмма
  `content_extra`, `metadata`, `triage_error`) и список/поиск «Событий»
  маскируют строку через `redact_event_row` до разбора и до `esc`. Панель графа
  (`panel_events.recent_events_status`: `snippet`, `subject`) и `event_links.timeline_events`
  (`content_preview`) маскируют текст до обрезки, чтобы обрезка не оставила половину ключа.
- **Комната агентов** (`room_inbox`, `room_history`, `room_tasks`, `room_task_history`,
  `room_task_questions`; модуль `vera_mcp/room_redact.py`: `messages_view`, `tasks_view`,
  `events_view`, `questions_view`) маскируют только свободный текст: `body`; `title`, `note`,
  `next_action`, `last_progress_text`, `waiting_reason` и `refs[].excerpt`; `text` события
  журнала; `question` и `answers[].text`. `message_id`, `task_id`, `id`, `from`/`to`,
  `status`, `fencing_token`, поля аренды, время, `refs.kind/ref` остаются байт в байт:
  хранится и сверяется сырое, поэтому повтор `message_id` по-прежнему схлопывается, а
  `room_post` возвращает сообщение через `message_view`. Так же через `task_view`/`question_view`
  маскируют ответ все инструменты, возвращающие задачу или вопрос (open, claim, update,
  progress, state, wait, next, release, metadata_correct, handoff*, attested_complete,
  ask/answer_ack). В `event.data` маскируются `before`/`after`, `next_action`, `title`, `note`,
  `reason`, `result`, `question`, `text` и `refs[].excerpt`. Задачные инструменты живут в
  `room_task_tools.py`, общие типы в `room_common.py`; имена инструментов и порядок
  `ROOM_TOOLS` не менялись, `room_task_cancel` добавлен в конец. Ответ `room_task_cancel`
  идёт через `task_view`, причина (`note`, `event.text`, `event.data.reason`) маскируется как
  свободный текст. Отменить может только держатель живой аренды либо создатель задачи без
  живой аренды, с текущим `fencing_token`; права owner и dot не расширены.

## Граница LLM (`redact_input`)

Всё, что Vera отправляет внешнему провайдеру, маскируется `redact_view` на
единственной границе — `vera_shared.llm.client`: `chat`, `chat_async` и `embed`
получают `redact_input: bool = True`. Покрыты без правок вызывающих: brain-search
(история, синтез, агент), triage (одиночный и батч), `rel_extract`, `pair_roles`,
`identity`, `clusters`, `fold` (в нём же голосовая выжимка `voice_distill` и
`claude_distill` — второй проход по транскрипту не нужен, он тот же), vision.
Помощники `redact_messages(messages)` и `redact_embed_input(text)` лежат в
`vera_shared.llm.redact_boundary`: маскируют строковый `content` и части
`{"type": "text"}`, возвращают копии (вход не мутируется), части `image_url`/audio
и `data:` URI не трогают. `redact_input=False` — только осознанный opt-out.

Хранимые события остаются сырыми: FTS, `identifier_hits` и точные совпадения
считаются по ним до вызова, маскируется лишь исходящий текст (в том числе вход
embedding-эндпоинта). Лог тела ответа апстрима (`bot-telegram` `save_event`,
dashboard `entities_routes`, `_short` в `broker_client`)
проходит через `redact_view`. Предел: эвристика ловит только помеченные формы
(`token=...`, префиксы ключей); пароль «в свободной форме» не маскируется.
Тесты: `tests/unit/test_llm_redact_boundary.py` (синтетический CANARY).

Следствия. Ответы LLM, записываемые обратно в БД (саммари triage, голосовая
выжимка), теперь содержат маску вместо секрета — так задумано. Проверка цитат
`pair_roles` сравнивает с сырым текстом, поэтому цитата с замаскированным
секретом не подтвердится. Аудио-загрузка whisper обходит текстовое маскирование
по замыслу. Также маскируются `tool_calls[].function.arguments` и части
`input_text`.

## Выход из дашборда только POST (2026-11-12)

`POST /api/logout` за `same_origin_or_403`; меню отправляет форму. `GET /api/logout`
больше не трогает сессию и ведёт на главную: раньше выход по GET позволял чужому сайту
разлогинить владельца картинкой или ссылкой (`logout`, `logout_link` в `auth_routes.py`).
В меню рядом с "Настройки" появилась ссылка "Подтверждения" на `/approvals`.


## Conversational password values

`redact_passwords` runs before generic presentation patterns. It masks values
placed before an explicit password declaration (including Russian suffix
phrases), quoted passphrases, and password values containing punctuation.
The shared `redact_view` boundary applies this to recent events, recall previews,
model evidence and generated answers. Source events and credentials are unchanged.
Tests use synthetic values only; ordinary statements about passwords remain readable.
