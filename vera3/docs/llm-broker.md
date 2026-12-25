# LLM via AIbroker (broker-only mode)

Since 2026-06-26 Vera is **broker-only**, and since 2026-06-29 it holds
**no LLM keys at all**. `chat()`, `embed()`, vision and transcribe either
succeed via [AIbroker](https://aib.zapleo.com) or raise `LLMCallFailed`.
The `tokens` table was **dropped** (migration 008) — there is no local
pool, dormant or otherwise. Every provider key lives in the broker.

## Why fully on broker

- Single source of truth for keys, cost tracking, cooldowns.
- One project (`vera`) in broker with `daily_cost_cap_usd=5.0`.
- New projects (Stepan, …) share the same pool — better utilization.
- Health monitor in broker pings every key every 10 min.
- Vera-side code stays tiny: just `broker_client.py` + a 70-line
  `client.py` facade. No routing chains, no cost guards, no provider
  registry to maintain.

## How it works

```
   Vera                         AIbroker
   ─────────                    ──────────
   chat()                       /v1/chat?capability=chat:fast
     │                            │
     ├── _require_broker()        ├── pick_and_reserve() — chain free-first
     ├── chat_via_broker() ──────►├── check_caps()
     │                            ├── call_llm(provider, key, …)
     │                            └── record_usage()
     │  ◄── 200 {text,meta} ─────┘
     ├── _log_usage()  (mirror row to vera.usage_log)
     └── return (text, meta)
```

**`cost_usd` may be null.** The subscription route answers with
`cost_usd: null`. `_chat_meta` (and embed meta) coalesce it to `0.0`, and every
reader of `meta["cost_usd"]` / the `/search` response uses `… or 0.0`, never
`.get("cost_usd", 0.0)` — a present-but-null key bypasses that default. Before
06.12.2026 brain-search `synthesis.answer` passed `None` into
`AnswerResponse.cost_usd: float`, and every `vera_recall` failed with 500
"brain-search error" (Room #7895).

`_chat_meta` also carries `cache_read_tokens` and `cache_write_tokens` from the
broker response (the subset of `tokens_in` read from / written to the provider's
prompt cache, B1; missing, null or non-numeric → `0`, via `_count`). They are not written to Vera's
`usage_log`; server agents read them per call for the H2 cache share
(`cache_share`, [agent-runtime.md](agent-runtime.md)). `embed_via_broker` remembers the
model of the last embedding answer in the process (`last_embed_model`); brain-search keys
its query-vector cache by it.

If broker returns non-2xx or network error → `BrokerCallFailed` →
re-raised as `LLMCallFailed`. Caller decides:
- **brain-triage** worker: returns event to `pending` status; next tick
  retries (see `worker.py:255`).
- **bot-telegram**: sends user a soft "временно недоступно".
- **brain-search**: returns 502 to the dashboard call.

## Async jobs (`/v1/jobs`) — the default path since 2026-07-10

`chat()`/`chat_via_broker()` hold a connection open for the whole call —
a slow provider can 504 the caller. The broker also exposes a submit+poll
shape for any chat capability (`chat:fast/smart/code/edit/deep`,
`structured`, `prefilter`, `translate`, `vision` — NOT
`embedding`/`transcription`, those stay sync, they're fast):
`POST /v1/jobs?capability=X` → `202 {job_id, poll_url, poll_after_s}`,
then `GET /v1/jobs/{id}` until `status` is `done`/`error` (broker times
out a stuck job to `error` after ~20 min server-side).

`broker_client.chat_async_via_broker()` / `client.chat_async()` mirror
`chat_via_broker()`/`chat()`'s exact signature and error contract
(`BrokerCallFailed`/`LLMCallFailed`) — same `usage_log` mirroring via
`_log_usage()`, same `request_id`/`key_label` capture.
`JOB_POLL_DEADLINE_S` (env `BROKER_JOB_DEADLINE_S`, default **120s** —
matches the old sync `BROKER_TIMEOUT_S` so callers get the same latency
ceiling they had before) bounds the poll loop client-side, independent
of the broker's own ~20-min stale-job timeout. For an agent chain the broker
answers the submit with `wait_s`, the longest the chain may run; a caller
without its own `poll_deadline_s` waits at least that long, so the answer of
the last model is not lost. The job is still submitted once. brain-triage passes
`poll_deadline_s=JOB_POLL_DEADLINE_S` itself: it has an outer limit per event and
returns for the waiting job later.

**Every chat-capability call site in Vera is on `chat_async()`** (migrated
2026-07-10, ahead of the broker disabling sync `/v1/chat`): brain-triage's
`worker.py` (`triage_one` + `triage_group_batch`, 16k+/day — the main
reason this exists), `vera_shared/graph/rel_extract.py`, brain-search's
`agent.py` (ReAct loop step) + `app.py` (direct-answer synthesis), and
media-worker's vision recognition (previously raw httpx bypassing
`broker_client` entirely — now also gets `usage_log` mirroring for free).
`chat()`/`chat_via_broker()` themselves are unchanged and still exist —
nothing in Vera calls them anymore, but removing them is a separate,
deliberate cleanup once the broker's sync endpoint is actually retired.

**Load-tested** (10 concurrent `chat_async()` calls against the live
broker, matching brain-triage's `CONCURRENCY=10`): completed in ~4s
wall-clock, well inside the 120s deadline. Found and fixed one real bug
in the process — `_log_usage` used `meta.get("provider", "broker")`-style
defaults, but `dict.get(key, default)` only falls back when the key is
*absent*; a broker response with `provider`/`model` present-but-`null`
(seen once under the 10-way burst — likely a broker-side race, not a
Vera bug) sailed straight through as `None` into `usage_log`'s `NOT NULL`
columns and crashed the insert. Fixed via `meta.get(...) or fallback`,
which catches both "missing" and "present but null/empty".

### Long poll (2026-12-23)

Plain polling sleeps 5–10 s between polls (`poll_after_s` of the broker), so a finished answer waited for the
next one. `chat_async(long_poll=True)` holds the poll open instead (`?wait=`, `LONG_POLL_S` = 10 s) and gets the
answer as soon as the job ends. A job that is still pending, a network error or a 429 is polled again after
`LONG_POLL_RETRY_S` = 2 s. The job priority does not change, unlike `interactive=True`. brain-triage uses it for both
its calls, media-worker for photos: the dispatcher waits for their text. brain-triage adds `interactive=True` for live
messages (`claim.is_live`), so the Broker claims them before mailings and the archive; with both flags the pause
between polls stays 2 s.

`interactive=True` alone (urgent poll) used to repeat a failed poll every 0.25 s for the whole deadline — four
requests a second per waiting answer against a broker that is down. Now the first repeat waits
`INTERACTIVE_RETRY_S` = 0.25 s and every next failure in a row doubles it up to `LONG_POLL_RETRY_S` (0.25 → 0.5 → 1
→ 2 s); an answer of the broker (`pending`) starts the series again from 0.25 s.

### Resuming a job the broker is still working on (2026-09-12)

When the client's poll ceiling (`poll_deadline_s`) passes while the job is
still `pending`, `chat_async_via_broker` raises **`BrokerJobPending`** — a
`BrokerCallFailed` subclass carrying `job_id` — and `client.chat_async`
maps it to **`LLMJobPending(job_id)`** (also an `LLMCallFailed`, so every
existing `except` keeps working). It does **not** touch the circuit
breaker: a slow broker is not a dead pool, and one long vision job must
not close the capability for 30 minutes.

The caller may pass `resume_job_id=` on its next attempt: the client then
polls `GET /v1/jobs/{id}` instead of `POST`-ing the same payload again. A
`404` (`BrokerJobGone` — the broker's 7-day retention purged it) falls back
to a fresh submit. Both paths share one `_poll_job` loop.

A resumed job that already reached **`error`** (`BrokerJobErrored`) is also
resubmitted rather than replayed (2026-09-13). Replaying it returned the old
failure instantly on every retry — one dead vision job (484699, "no provider
… gave up after 8 retries") opened Vera's vision circuit for 30 minutes
twice in 45 minutes, stalling every photo. Its failure was already counted
when it happened; the fresh job decides. On the media-worker side the retry
path now strips `media_job_id` before merging `carry_meta`, so the id lives
only while the broker job is alive (carry re-supplies it for "still
pending", any other failure clears it).

Why: 2026-09-12 three of Vera's vision jobs sat **1 500 s** in the broker's
queue (its stale-running sweep) before finishing in 93–139 s. Vera gave up
at 900 s, retried 2 minutes later with a fresh `POST`, and the broker
computed each image twice. media-worker stores the id as
`metadata.media_job_id` on the retry path and forgets it on success.

### A submit whose answer was lost (2026-12-24)

`chat_async(on_submitted=)` is awaited with the job id and the prompt version after the broker accepts the job and
before the first poll, so a caller can save the id. `chat_async(idempotency_key=)` covers the time before that: it goes
out as `Idempotency-Key`, with a queue or a capability, and a repeat with the same key and payload returns the same job
in any state. The caller must save the key before the call. The broker keeps a key as long as its job. Two cases need another key,
and the client derives it, the same for every repeat: the resumed job failed or was cancelled (`<key>.<job id>`), or the broker answers 409
because the payload changed (`<key>.changed`). media-worker uses both for photos.
A cancelled job raises `BrokerJobCancelled`. It is replaced only for a caller that passes a key and not `resume_only`;
for the others it stays a plain failure, as before.

The key goes out only when the caller gave one (2026-12-25, DB-08). Without a key the broker itself returns an identical
job that is still pending or running (30-minute window); a request with `Idempotency-Key` is excluded from that. So a
random key made by the client would turn every repeat of a caller after `LLMJobPending` (brain-triage) into a new paid job.

A connection lost after the request may have reached the broker (`BrokerCallFailed.code == NETWORK`: reset, protocol
error, write timeout) is repeated **once** by `_send_job` (`SUBMIT_RETRIES`, pause `SUBMIT_RETRY_PAUSE_S` = 0.5 s), with
the same key or, without one, as the same request. With a key the broker returns the accepted job in any state. Without
a key it does so while the job is unfinished; a job that finished within the pause is computed a second time. A **read
timeout without a key is not repeated**: after `BROKER_TIMEOUT_S` the job has most likely finished, and the repeat would
be billed again. Also not repeated: a connect timeout (`UNREACHABLE`) and a full local connection pool (`LOCAL_POOL`),
where nothing was sent, any HTTP answer of the broker (5xx and 429 stay the caller's decision) and a 409 after such a
repeat (the first attempt may have created the job, a derived key would create another). The caller still sees one call
and one failure, its own attempt count does not grow. Only the exception class goes to the INFO log, never the request
content. `_send_job` is shared by the capability/queue route and `require_queue`; `nightly_analyst` posts directly,
without a key and without the repeat.

### A failed POLL is not a failed job (2026-09-13)

`_poll_job` treats network errors and `429/500/502/503/504` on
`GET /v1/jobs/{id}` as "don't know yet": it logs a warning and keeps polling
until the ceiling, and at the ceiling raises `BrokerJobPending(job_id)` like
any slow job — so the caller can resume it. Before, one Cloudflare 502 on a
poll raised a plain `BrokerCallFailed`, the job id was lost, and media-worker
resubmitted the photo on retry while the broker was still computing the
first copy. Other 4xx still fail (404 stays `BrokerJobGone`). Error bodies
are squashed to one line (`_short`): the Cloudflare HTML page used to spill
multi-line into logs and `triage_error`.

## Circuit breaker (2026-07-17)

Broker logs showed 75% of Vera's `chat:fast` jobs over 48h dying on
«daily budget cap reached», each retried 8-9 times broker-side — thousands
of doomed jobs clogging the queue and delaying live ones by 4-5 minutes.

`vera_shared/llm/circuit.py` classifies fatal broker errors
(`classify_broker_error()`) and stores a per-capability cooldown in
`app_control` (key `llm_cooldown:<capability>`):

- «daily budget cap reached» → short probe cooldown
  `budget_cap_cooldown_min` (Settings UI, default 30 min), never later than
  the next **00:00 UTC** (`next_utc_midnight()` — when the broker resets the
  daily cap; if midnight is closer than the probe interval we wait exactly
  until then).

  **Incident 2026-07-31** — this used to block until the next UTC midnight
  outright. A cap error at 00:25 froze vision for 23.5 h: the free gemini
  keys were only in a minute-long cooldown, the paid fallback hit *its own*
  cap and openrouter returned RateLimitError, so that single minute looked
  fatal. Minutes later the pool recovered, but Vera had stopped sending and
  the photo queue sat still for half a day against an idle broker. The
  broker's «retry after 00:00 UTC» refers to *one key*, not the capability,
  so it can't be trusted as a blackout window. Probing every 30 min costs at
  most ~48 doomed jobs/day (versus the thousands the breaker was built to
  stop) and caps the stall at 30 min instead of 24 h.
- «no provider available» → cooldown for `no_provider_cooldown_min`
  minutes (Settings UI, default 30) — the pool may recover sooner.
- anything else → no cooldown (transient, retry as before).

The reason comes from the broker's **code**, the text is the fallback (2026-12-25, DB-08). `BrokerCallFailed.code`
holds `error_code` of a failed job (`BrokerJobErrored`), `error.code`/`error.type` of a refused request, or
`NETWORK`/`UNREACHABLE`/`LOCAL_POOL` for a connection failure; `status` holds the HTTP status. `client._circuit_note` passes both to
`note_llm_failure(capability, message, code=, status=)`. `classify_broker_error(message, code)` maps codes from
`BROKER_CODE_KINDS` (`budget_exhausted` → `budget_cap`); an unknown or missing code falls back to the old text match.
`is_outage_error(message, code=, status=)` is true for `NETWORK`/`UNREACHABLE` or a 5xx status, false for `LOCAL_POOL`
(no free connection in our own pool says nothing about the broker) and for any other status, and only without both looks at the text. brain-triage still calls both with the text alone — that path is
unchanged.

`client.chat()/chat_async()/embed()` call `_circuit_precheck()` before
submitting: an open circuit raises `LLMCoolingDown` **instantly, without
creating a broker job**. `LLMCoolingDown` subclasses `LLMCallFailed`, so
every existing `except LLMCallFailed` branch keeps working. On
`BrokerCallFailed` the error is classified via `note_llm_failure()`
(never masks the original exception); a successful call closes the
circuit early via `reset_llm_cooldown()`.

Workers additionally gate their claim loops so events aren't claimed
into guaranteed failure: brain-triage `worker.py` checks
`llm_cooldown_remaining_s("chat:fast")` and sleeps in ≤60s slices, logging
«LLM circuit open»; media-worker checks `"vision"` and keeps polling for
voice only (see [`media-worker.md`](media-worker.md)).

### Broker-outage breaker (`vera_shared/llm/outage.py`)

The classes above are *pool* failures. A 5xx / transport error from the
broker itself fell into `other` and was recorded nowhere: during the
2026-10 outage two brain-triage replicas sent ~16 400 requests (HTTP 500 on
`/v1/jobs` and `/v1/embed`) in 77 minutes, because `LLMCallFailed` returned
events to `pending` and the claim loop retried every 5s.

`note_llm_failure()` now routes errors matching `is_outage_error()`
(`broker 5xx`, `broker poll 5xx`, `broker network`) to
`note_broker_outage()`. State is **in-process and shared by every
capability** (the broker is down, not one pool). After
`OUTAGE_THRESHOLD` (3) consecutive failures calls are rejected instantly
(`LLMCoolingDown`) for `pause_for(level)` = 30s, 60s, 120s, … capped at
300s. After the window the next call is a probe: failing reopens with the
next level, any success (`reset_llm_cooldown()` -> `note_broker_ok()`)
closes it and resets the level. Failures of calls already in flight while
open do not escalate the pause. One WARNING on open, one INFO on close, no
per-call logging.

Because `llm_cooldown_remaining_s()` returns `max(per-capability cooldown,
outage_remaining_s())`, every consumer respects it with no extra code:
`chat`/`chat_async`/`embed` prechecks, brain-triage claim loop and
reembed, media-worker, claude_session worker. `reset_outage()` exists for
tests. Per-replica: each process learns about the outage itself after 3
failures, so the worst case is 3 requests per replica per window.

### In-process cooldown cache

The cooldown is read **twice per LLM call** — `_circuit_precheck()` before,
`_circuit_reset()` after — and three times in triage, where
`resolve_triage_capability()` checks the same capability first. Each read
was its own session: pool checkout with `pool_pre_ping`, `SELECT`, `COMMIT`.
Individually cheap (`app_control.key` is the primary key), but with 5
replicas × `TRIAGE_CONCURRENCY=10` it is steady traffic that can never
change the answer — a cooldown moves once every tens of minutes.

`circuit.py` caches it for `_CACHE_TTL_S` (5s). Two properties matter:

- It caches the **expiry instant**, not the remaining seconds, so the
  countdown keeps ticking correctly inside the TTL. Caching the remainder
  would freeze it and hold the circuit open past its deadline.
- `reset_llm_cooldown()` skips the DB entirely when the cache says there is
  no cooldown to clear — that removes the second read on the happy path.

A cooldown opened by *another* replica becomes visible after at most the TTL.
For a 30-minute pause that is nothing. `forget_cooldowns()` drops the cache;
the `sqlite_db` test fixture calls it, because the cache outlives a test's
database and would otherwise leak an open circuit into the next test.

## What got deleted

- `vera_shared/llm/cost_guard.py` — broker now decides caps
- `vera_shared/llm/registry.py` — broker knows providers
- `vera_shared/llm/routing.py` reduced to a `Capability` Literal alias
- `vera_shared/tokens/` package — entire local pool (repository, model,
  crypto moved out). Removed 2026-06-29.
- the token ORM model + the `tokens` Postgres table (migration 008)
- `usage_log.token_id` FK column (migration 008)
- `client.py` 470 → 86 lines (broker facade only)
- bot `/stats` no longer counts local keys; dashboard `/tokens` is an
  info page pointing at the broker

## What survives

- `vera_shared/crypto.py` — Fernet helpers (moved here from
  `tokens/crypto.py`), used by ingestors to encrypt Gmail OAuth refresh
  tokens, IG sessionid, TG userbot sessions. These are session secrets,
  NOT LLM keys — different domain.
- `usage_log` table — broker_client mirrors every call into it so
  dashboard charts keep working without hitting broker. Also captures
  `request_id`/`key_label` from the broker's response (see
  `domain-model.md`).
- The shared `httpx.AsyncClient` in `broker_client._client()` is built
  under an `asyncio.Lock` with a double-checked `if _http is None` — two
  concurrent first-callers used to be able to race and each construct
  their own client, leaking one.
- Code layout (2026-11-12): `broker_client.py` keeps config, the shared
  client, the `usage_log` mirror and the three entry points
  (`chat_via_broker`, `chat_async_via_broker`, `embed_via_broker`);
  exceptions (`BrokerCallFailed`, `BrokerJobPending`, `BrokerJobGone`,
  `BrokerJobErrored`) and `_short` live in `broker_errors.py`; the job poll
  loop is `broker_jobs.poll_job` (returns the `done` body, raises otherwise).
  Every old name is still importable from `broker_client`. Config, `_http`
  and `_log_usage` stay in `broker_client` on purpose: tests and
  `client.close_http_client` patch/reset them as attributes of that module.

## Env vars

| Var | Value (server `.env`) |
|---|---|
| `BROKER_URL` | `https://aib.zapleo.com` |
| `BROKER_PROJECT_KEY` | `aib_prj_…` (one-shot from broker `/admin/projects`) |
| `BROKER_TIMEOUT_S` | HTTP **read** timeout, default `60` (was one `120` for everything); `/v1/embed` waits at least `120` |

HTTP timeouts are separate (2026-12-25, DB-08): connect `BROKER_CONNECT_TIMEOUT_S` = 5 s, read
`BROKER_TIMEOUT_S`, write `BROKER_WRITE_TIMEOUT_S` = 30 s, pool `BROKER_POOL_TIMEOUT_S` = 10 s (constants in
`broker_client`, built by `_timeouts()`). One 120 s limit for all of them kept a call to an unreachable host waiting
two minutes; now it fails after 5 s with `BrokerCallFailed.code == UNREACHABLE` and opens the outage breaker as before.
The read timeout stays above `LONG_POLL_S` (10 s), so a long poll is never cut by it. `/v1/embed` answers in the same
request while the broker may try up to five keys for 60 s each, so it keeps the former 120 s (`BROKER_EMBED_TIMEOUT_S`).

Set in `docker-compose.yml` for `brain-triage`, `brain-search`,
`bot-telegram`, `dashboard`. If either `BROKER_URL` or
`BROKER_PROJECT_KEY` is missing at runtime, `chat()`/`embed()` raise
immediately at first call — fail-fast.

## Monitoring broker availability

`vera3-monitor.sh` (cron `*/5 * * * *`) probes `${BROKER_URL}/healthz`.
Logic:
- 1 failed probe → silent (transient — maybe deploy in progress).
- 2 consecutive failures, then the common alert streak → `broker_offline`
  alert to the Office with throttle 60 min.
- `monitor_ok_streak` successful probes in a row → recovery notice to the Office.

State counter: `/var/lib/vera3-monitor/broker_fail_streak`.

## Resuming after an outage

The triage worker is self-healing. Events stay in `triage_status='pending'`
while broker is down (ingestors keep writing them in). When broker comes
back, the next `_claim_batch` tick grabs the oldest pendings in batches
of `TRIAGE_BATCH_SIZE=16` per worker (`BRAIN_TRIAGE_REPLICAS=2` by default,
configurable — see `brain.md`). A 10-min outage at typical Vera traffic
(~1 msg/min) yields ~10 pending events, cleared in one tick.

## If the broker is down for hours

Only the LLM path is affected; ingest keeps writing, so nothing is lost —
events pile up in `triage_status='pending'` and drain once the broker is
back. There is no local fallback by design (Vera has no keys). The fix is
always "restore the broker", not "fail over inside Vera". The broker
itself has the redundancy: many keys across many providers, free-first
chains, health monitoring. `vera3-monitor.sh` alerts the Office if the
broker's `/healthz` stays unreachable (see `monitor-notifications.md`).

## Verifying it's working

```bash
# Broker-side: see Vera's calls
ssh hetzner-root "docker exec aibroker-postgres psql -U aibroker -d aibroker -c \"
  SELECT u.workflow, u.provider, COUNT(*) AS calls
  FROM usage_log u JOIN projects p ON p.id=u.project_id
  WHERE p.name='vera' AND u.created_at > now() - interval '1 hour'
  GROUP BY 1,2 ORDER BY 3 DESC\""

# Vera-side: same period, should match approximately
ssh hetzner-root "docker exec vera3-postgres psql -U vera -d vera -c \"
  SELECT provider, workflow, COUNT(*) AS calls
  FROM usage_log WHERE created_at > now() - interval '1 hour'
  GROUP BY 1,2 ORDER BY 3 DESC\""
```

## Agent route queues (Office redesign B3, 2026-12-19)

Triage, media vision and the Claude-session parser call the broker with
`queue=` (`vera_shared/llm/queue_route.py`: `agent.triage`,
`agent.media-vision`, `agent.session-parser`; the merge phase uses the system
queue of its `merge_capability`, which exists in the broker already). It is
**opt-in**: `AGENT_QUEUES=on` in the service env turns every queue on, a comma
separated list of names (`AGENT_QUEUES=agent.memory`) only those; unset or `off` means the capability route everywhere (exact rollback, no code
deploy). A call falls back to its old `capability=` only on the broker's structured
refusal sent before any job exists: HTTP 404 with `error.type=queue_absent` or
HTTP 503 with `error.type=queues_off`, and `error.stage=before_job`. Crossed
pairs, another or missing stage, or any other type: raised, no second POST, no
text matching. Only an older broker with no `error` object is matched by its
text, as a pair (404 `unknown route queue`, 503 `route queues are switched off`).
The absence is remembered for 60 s. Any other refusal or error is raised and never retried
on another route, so no job is submitted twice. Step 1 ships the client only;
step 2, after B2, defines the queues with measured steps. A queue is defined in
the broker (`/management/queues`, part B2), not here; a non-system queue has at
most 5 steps and no free-first reshaping, so it is not a copy of `vision` or
`chat:fast` — measure before activating.

**`agent.triage` (2026-12-23).** The first pass of an incoming event waited 60 s on a hung
provider call before the next step, so slow events took 65-75 s. The queue has the free
providers of `chat:fast` with 6-18 s per step and a 65 s deadline, no paid step. The
deadline stays above 60 s on purpose: below that the broker fails the job instead of
requeueing it. `brain-triage` reads `AGENT_QUEUES` from the server env. Turn it on with
`AGENT_QUEUES=agent.memory,agent.triage`, turn it off by removing the name; both need the
containers recreated.

Memory (plan 6.3, [memory-entry.md](memory-entry.md)): `memory-judge` and the
memory `find` call only the queue `memory_queue()` — `MEMORY_AGENT_QUEUE`, default
`agent.memory`, with `require_queue`. The chain Sonnet → Sol → free Gemini → paid Gemini is
defined on that broker queue, not in Vera; until it exists memory works without a model.
The ordinary search `agent-loop` stays on `chat:smart`.

Helpers in `queue_route.py`: `queue_enabled(queue)` reads the `AGENT_QUEUES`
switch; `is_queue_absent(status, message, refusal)` is the only fallback test;
`system_queue_for(capability)` names the built-in queue of a capability; `queue_usable(queue)` is false while the queue is switched off or
remembered absent; `mark_absent(queue)` starts the 60 s memory;
`reset_absent()` clears it (tests).

The decision tables are `STRUCTURED_ABSENT` (404 `queue_absent`, 503
`queues_off`, stage `STAGE_BEFORE_JOB`) and `LEGACY_ABSENT` (older broker text
pairs) in `queue_route.py`.
