# Domain model

Authoritative: `vera3/shared/vera_shared/db/models.py` +
`vera3/shared/vera_shared/db/models_*.py` + `vera3/infra/migrations/`.

## Core tables

### `events`

Append-only signal log. Every observation enters here.

| Column | Notes |
|---|---|
| `id` | BIGSERIAL |
| `source` | `telegram` / `gmail` / `instagram` / `vera_chat` / `vera_memory` / `perplexity` / `monitor` |
| `source_event_id` | Stable per-source identifier; uniqueness key |
| `account` | Email / username / handle that received or sent the event |
| `category` | source-specific (e.g. `user`, `channel`, `email`) |
| `content_text` | Plain text body. Media → placeholder strings. |
| `occurred_at` | When the event happened (sender clock) |
| `received_at` | When Vera saw it |
| `triage_status` | `pending` / `processing` / `done` / `error` / `dead` (retries exhausted) / `superseded` (legacy semantic dedup; since plan 6.3 a similar fact updates the existing row, `superseded` only when that row is busy — see `memory-entry.md`) / `media_pending` (photo/voice waiting on broker vision/transcription) / `hidden` (owner hid the event; no worker takes it, unhide restores the previous status — `vera_shared/events/visibility.py`). Full lifecycle: `architecture.md`, «`events.triage_status`» |
| `triage_metadata` | JSONB: importance, topics, people, signals, needs_action |
| `importance` | 0-100 (denormalized from triage_metadata for fast filters) |
| `metadata` | JSONB, source-specific (chat_id, sender_username, direction, …) |

Поля `metadata`, о которых надо знать за пределами их источника:

| Поле | Где | Смысл |
|---|---|---|
| `author_role` / `author_label` | все разговорные источники | контракт авторства, см. `sources.md`. Потребители обязаны смотреть сюда, а не на `chat_title` |
| `sender_id` | telegram / instagram / slack | id автора для алиаса в графе; на него смотрит `ingest.authorship` |
| `meeting_id` / `part` | voice | части одной длинной встречи, разрезанной предохранителем по длительности; у первой части `meeting_id` совпадает с `source_event_id` |
| `transcript_chars` / `windows` / `truncated` / `distilled` / `merged` | voice | отчёт о свёртке расшифровки: сколько было символов, на сколько окон разбили, упёрлись ли в аварийный потолок, вышло ли осмыслить и как слили части (`llm` / `mechanical`) |
| `thread_ts` / `in_thread` | slack | ответ в треде против сообщения в канале |

Embedding is **not** a column on `events` (migration 011 moved it out —
see `event_embeddings` below). Any ORM code doing `select(EventRow)` that
still references `embedding_voyage_3` will crash with `UndefinedColumnError`
— this happened once already after the split; the mapped_column was
removed from `EventRow` and only a comment marks where it used to live.

### `events.graphiti_episode_uuid` — историческая колонка

Колонка есть в БД, ORM-атрибута у неё нет, и никто её не пишет и не
читает. Заполнена у 530 строк из 448k, последняя — 2026-06-08.

Откуда: Vera 2 гоняла все события через библиотеку Graphiti во внешний
граф (Neo4j Aura) и складывала сюда id эпизода. В Vera 3 ни Graphiti, ни
Neo4j нет: граф материализован прямо в Postgres (`models_graph.py` +
`vera_shared/graph/`), связи извлекает `graph/rel_extract.py`. Значения
попали в Vera 3 не работой графа, а sync-bridge'ем, который просто копировал
строки из SQLite Vera 2; bridge удалён 2026-07-10 (коммит `5d403aaa`), и
SQLite Vera 2 отключён 2026-06-09 — отсюда дата последней записи.

Колонку НЕ дропаем: в ней настоящие id эпизодов из Vera 2, это исторические
данные, и решение их выбросить — отдельное решение владельца. Если что-то в
графе выглядит пустым, искать причину надо в `vera_shared/graph/`, а не
здесь: тут ничего не сломалось, тут просто перестали писать.

For `source='telegram'`, `metadata.chat_kind` is `private` / `group` /
`channel` / `other` — the single field for that distinction. Computed by
`vera_shared.media_policy.classify_chat_kind()`. Supergroups are a
Telethon `Channel` object just like broadcast channels — only
`chat.megagroup` tells them apart, so `chat_kind` (not the legacy
`is_channel`/`is_group`/`is_supergroup` fields, kept for back-compat but
don't rely on them) is the correct signal for "is this a real group chat."
`brain_triage.worker.chat_kind()` recomputes the same classification from
older `chat_type`/`is_supergroup` fields for events written before this
field existed — no backfill/migration needed.

The legacy fields are still written and still read, so they stay
(checked 2026-12-26, pult stage 8): `is_channel` + `is_group is False`
(a Telegram `Channel` object, broadcast or supergroup) gates the
owner's channel rule in `vera_shared/inbox/policy.py` and
`dashboard/console/inbox/{routing_gate,handover}.py`; `is_group` marks
basic groups in `dashboard/console/inbox/answered.py` and is also written
by the WhatsApp and Zalo receivers; `is_supergroup` is the fallback for
events without `chat_kind` in `brain_triage/claim.py`,
`vera_shared/inbox/business.py` and `dashboard/console/finance/sources.py`.

### `event_embeddings` (migration 011)

`EventEmbeddingRow` — Voyage embedding, split out of `events` into its own
narrow table: `event_id` (PK, FK → `events.id` ON DELETE CASCADE),
`embedding_vec` (`halfvec(1024)` NOT NULL, raw SQL only, not in the ORM; the legacy JSONB `embedding` was dropped by 039), `created_at`. Reason: embeddings
inline made `events` ~3.9GB, so every `COUNT`/`GROUP BY` scanned the whole
table. Search/dedup/triage all read/write this table via `LEFT JOIN
event_embeddings ee ON ee.event_id = events.id` — never the old column.

### `usage_log`

LLM call accounting. Mirror of the broker's view for dashboard/analytics.
Vera has **no `tokens` table** — dropped in migration 008. All provider
keys live in AIbroker; Vera holds none. See `llm-broker.md`.

`request_id` and `key_label` (migration 012) — captured from the broker's
chat (`/v1/jobs` submit+poll since the 2026-07 async migration — see
`llm-broker.md`) and `/v1/embed` responses (`request_id` arrives as an
int, cast to `str` before insert — the column is `VARCHAR`). Joined into the
dashboard's `/events` («Входящее») page via a `LEFT JOIN LATERAL` on
the latest row per `event_id`, showing which model/tokens/cost produced
each event's triage. Batch-triaged group messages share ONE `usage_log`
row (the broker call covers N events) — the log page shows those as
"в пачке ✓" rather than a blank, since the event genuinely was processed,
just not with its own billed row.

### Source-specific config

| Table | Purpose |
|---|---|
| `gmail_accounts` | OAuth state per mailbox. `refresh_token_enc`, `last_polled_at`, `is_active`. |
| `telegram_sessions` | Telethon MTProto session (StringSession), encrypted. |
| `instagram_sessions` | Зашифрованная сессия удалённого приёма Instagram; таблица сохранена. |
| `trello_boards` (migration 022) | Курсоры удалённого приёма Trello; таблица сохранена. |
| `slack_auth` / `SlackAuthRow` (migration 025) | Пользовательский токен Slack (`xoxp-`) под `crypto`: `team_id` (уникален), `team_name`, `user_id`, `username`, `token_enc`, `is_active`, `last_ok_at`, `last_error`. Заполняется из дашборда (`/api/slack/start`). `SLACK_USER_TOKEN` в env остаётся запасным путём. |
| `slack_conversations` (migration 024) | Курсор обхода на канал/личку/группу: `last_ts` (`ts` сообщения — он же и время, и идентификатор), `kind`, `is_private`, `is_active`, `last_error`. Токен Slack — в `infra/.env`, в БД его нет. |
| `slack_threads` (migration 024) | Треды под наблюдением: `thread_ts`, `last_reply_ts`, `last_activity_at`, `last_polled_at`. Нужна потому, что `conversations.history` не отдаёт ответы в тредах, а тред со старым корневым сообщением в истории не появляется вовсе. |

Таблица `sources` и её ORM-модель удалены миграцией 023: их не читал и не
писал ни один ингестор — состояние обхода живёт в перечисленных выше per-source
таблицах, а секреты в `infra/.env` либо в `*_sessions` под `crypto`.

### `project_membership` (migration 010)

Deterministic source of truth for `events.project`, replacing pure
LLM-guessing for `itstep`/`veranda`. Populated by
`ingestor-telegram/sync_projects.py` (manual/cron run) from:

| `kind` | `key` | Rule (see `vera_shared/projects/rules.py`) |
|---|---|---|
| `chat` | canonical chat_id (supergroup `-100` prefix stripped) | Telegram folder "ItStep" → `itstep`; chat title contains "veranda"/"веранда" → `veranda` |
| `account` | ILIKE pattern | Gmail account `%itstep.org%` → `itstep`; Slack workspace `Sintegrum Team/%` → `itstep` |
| `person` | Telegram sender_id | Derived: anyone who posted in a project chat (excluding owner) |

PK `(project, kind, key)` — a person/chat can belong to only one row per
project (but the same key can appear under multiple projects if someone
is in chats for two different projects).

BEER AI uses one explicit owner assignment. Set `kind=chat`, `key` to the canonical
group ID returned by `chat_key`, `project=beer-ai` and `source=owner:beer-ai`.
The primary Telegram account (`userbot`) must identify the chat as a group
(`chat_kind=group`, including supergroups). A conflicting chat membership blocks
the assignment. Titles, message text and model output cannot establish it.

The live ingestor applies this binding on insert. Triage checks it again for its
current batch. Folder sync skips this owner assignment during bulk updates.
Inbox filters use `events.project`. Fact extraction rechecks membership before
using `project:beer-ai` and keeps the existing personal and source access checks.
The memory vocabulary extends the model vocabulary only for this verified topic.

`brain_triage/worker.py::process_pending()` applies this after every
triage batch: chat/account membership overrides the LLM's `project`
guess, and any LLM-guessed `itstep`/`veranda` on a telegram chat that
ISN'T in `project_membership` gets reset to `other` (closes the loop —
LLM can no longer silently misclassify a chat as itstep/veranda that
membership doesn't recognize).

The `account` rule applies to **any** source, not just Gmail. Account values
don't overlap across sources (a work mailbox for gmail,
`<workspace>/<user>` for slack, `userbot` for telegram), so a membership
pattern hits exactly what it was written for.

Slack is covered by an owner's explicit rule: everything in the work workspace
is `itstep`. The LLM guess failed systematically on short replies — «)))» and
«згоден» landed in `family` and `personal`, 174 events out of 815 on
2026-08-27. Short messages carry no signal, so this is not a prompt problem;
it needs a deterministic rule.

**GitHub notification mail** is corrected right after the model answer, in
`brain_triage/postprocess.py`. `is_github_notification` accepts a `gmail` event
whose whole `From` header is `notifications@github.com`; `github_subject_repo`
reads the repository from the `[owner/repo]` subject prefix, never from the body;
`github_mail_project` picks the project.
`vera_shared.projects.rules.GITHUB_REPO_TO_PROJECT` maps repositories to the
existing vocabulary (software repositories are `other`: a new project key would
ripple through the schema, prompts and screens). For an unmapped or unreadable
repository only a `veranda` guess becomes `other`. The `account` rule above and
the Veranda recipient-address rule are owner rules and still apply afterwards.
Events triaged earlier are not rewritten.

**Jira is not ingested at all.** There is no Jira connector — only its email
notifications reach the brain (`jira@itstep.atlassian.net`, already classified
`itstep` because the sender domain is a strong signal). Issues, comments and
transitions themselves are absent, so "everything in Jira is itstep" currently
has nothing to attribute.

A fourth override in the same block handles `source='manual'` events
(notes inserted directly via `gateway`'s `/event/manual`, e.g. call
summaries, daily updates): if the event's own `metadata.project_hint`
is `itstep` or `stepan` (Stepan is an IT STEP Jakarta product, not a
separate project), `project` is forced to `itstep` — the note author's
own hint outranks the LLM's text-only guess, same precedence rule as
chat/account membership.

## Substrate (L1/L2/L3 graph)

Materialized in Postgres. Behind `vera_shared/graph/repo.py` API so a future
Neo4j swap stays inside `graph/`.

`graph/repo.py` — тонкий фасад (с 2026-11-12): реэкспортирует публичный API,
реализация разложена по агрегатам — `repo_entities.py` (`upsert_entity`,
`upsert_entity_linked`), `repo_entity_lookup.py` (`find_entity_by_name`,
`find_entity_by_alias`, `resolve_entity_exact`, `get_entity`,
`list_relationships`), `repo_relationships.py` (`upsert_relationship` и аудит
связей), `repo_memberships.py` (`upsert_membership`, `list_members`,
`find_project_chats`), `repo_identity_nodes.py` (`upsert_identity_node`,
`get_style_for_listener`, `get_global_style`), `repo_snapshot.py`
(`graph_snapshot`, `GRAPH_MAX_NODES`). Импорт `vera_shared.graph.repo.<имя>`
остаётся каноническим для сервисов.

ORM-модели графа: `db/models_graph.py` — фасад, реэкспортирует все модели и при
импорте регистрирует все таблицы графа на `Base.metadata`. Сами модели по
агрегатам: `models_graph_entities.py` (`EntityRow`, `EntityAvatarRow`,
`EntityAliasRow`, `MembershipRow`), `models_graph_relations.py`
(`RelationshipRow`, `PairStatsRow`, `ConnectionSuppressionRow`,
`MergeSuggestionRow`), `models_graph_layers.py` (`PatternRow`, `IdentityNodeRow`).

### L1 — Reality

- `entities` — resolved real-world thing (person, group, channel, place, project)
- `entity_aliases` — `(source, identifier) → entity_id` for identity resolution
- `memberships` — "X is in Y" (e.g. user is member of TG group)
- `relationships` — subject-predicate-object edges with `fact`, `confidence`.
  `derived_from_event_id` has an FK → `events.id` ON DELETE SET NULL
  (migration 013, added `NOT VALID` — enforces on new/changed rows without
  scanning/locking existing ones). Deleting an event no longer leaves a
  dangling reference in the graph.
- `entity_avatars` (migration 014) — profile-photo blob side-table
  (`EntityAvatarRow`: `entity_id` PK, `image` BYTEA, `mime`, `missing`,
  `fetched_at`). Kept out of the hot `entities` table. Written lazily+throttled
  by the ingestor-telegram avatar backfill; read by the dashboard
  console `vera_avatar` route, which falls back to an
  `initials_avatar_svg` when no photo is stored. Read/write primitives live in
  `vera_shared/graph/avatars.py` (`get_avatar`, `upsert_avatar`,
  `list_entities_needing_avatar`).

**Dedup review** («Вера» → «Дубли»): grouping by a bare normalized name was
removed (mostly *different* people sharing a first name — low precision);
`find_alias_collisions` groups entities sharing one
lowercased `@username` — the high-precision "real duplicate" signal (a channel
posting under its own handle spawns both a `channel` and a `person` entity for
one handle). Each candidate is shown with its avatar and a `get_entity_dossiers` context block (dominant project, top
chats, recent message snippets) so the owner can tell WHO an entity is before
merging. It matches a person's messages by the numeric tg_id in
`events.metadata->>'sender_id'` — indexed by migration 015
(`ix_events_tg_sender`, partial on `source='telegram'`) — and is **batched**
(4 set-based queries for all candidates in one session; per-entity fanout of
`get_entity_dossier` would exhaust the dashboard connection pool on a
~200-candidate page).

### Связи событий с людьми (migrations 042–044)

- `event_entities` — `(event_id, entity_id, role, token)` + `source_of_link`, `confidence`, `span`,
  `scope_ok`: автор / получатель / участник / упомянутый; производная таблица.
- `entity_nicknames` — прозвища с областью действия и статусом (`suggested` / `active` / `rejected`).
- `voice_speaker_map` — ярлык голоса в созвоне (или id отпечатка) → сущность.
- `link_cursor` — до какого `events.id` построен индекс. Описание — `links.md`.
- `pair_role_inferences` / `pair_role_runs` (045) — роли пары, выведенные моделью из переписки, и последний прогон (хэш пакета, маркер статистики, резюме, цена); производные. См. `identity.md`, «Роль по истории переписки».

### L2 — Patterns (reserved for future)

- `patterns` — `(trigger_signature, action_kind, weight)` learned from feedback

### L3 — Identity

- `identity_nodes` with `type ∈ {goal, value, nogo, style, self, preference, fact}`
- Style per relationship: `listener_entity_id` → payload with formality,
  avg length, sample messages

## MCP hub (migration 064)

`hub_upstreams` (upstream MCP servers by project; `secret_enc` is Fernet with
`HUB_SECRET_KEY`, a CHECK refuses plaintext), `hub_agents` (per-agent token
sha256 + grants), `hub_calls` (call metadata only, no arguments or results).
See [mcp-hub.md](./mcp-hub.md).

## Migrations

`vera3/infra/migrations/*.sql` — raw SQL. Apply with
`scripts/apply_migration.sh <file.sql>`: it refuses to run a version twice and
records it. There is no Alembic — the feature size has not justified the
overhead, and `vera_shared/db/migrations.py` does **not** exist (it was only
ever an idea in this doc).

The graph schema is bootstrapped from `infra/sql/graph_substrate.sql`, the only
file under `infra/sql/`. An `init.sql` referenced here until 2026-08-06 never
existed.

**What has run is recorded** in `schema_migrations` (migration 021, 2026-08-20,
backfilled from schema evidence):

```sql
SELECT version, applied_at FROM schema_migrations ORDER BY version;
```

Numbering is advisory: `009` and `014` are each used twice, and `018`/`019` were
never issued — the *filename* is the identity, not the number. Before the
tracking table, applied state could only be guessed from the schema, and that
misled this very review: migration `020` was called unapplied because the check
looked for `canonical_messages`, while it actually creates `v_messages`.

