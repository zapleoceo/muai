# Listener result ownership and current facts

Verified help commands first get Vera's preliminary answer (quick brain mode or
"passed to Dot", separate `preliminary` receipt; see
[voice-preliminary.md](voice-preliminary.md)), then open the existing Room task for
executor review. The executor either confirms (`VERA_PRELIMINARY_CONFIRMED`, no
second message) or supplements (one final). Doubts about the source, escalation and
reminders retain separate notices. Help commands never
run the personal-memory brain as a second final executor. `deliver_answer` also
rejects help finals at its delivery boundary, including after restart.
`claim_unless_accepted` retains Room-first lock ordering and reserves help finals
for the executor before or after handoff acceptance. Dispatch ACK and an offered
handoff are not execution acceptance; the existing fenced Room acceptance remains
authoritative. No new access, source credentials, or periodic publisher is added.

## Delivery and legacy data

`reserve_result` commits the executor reservation and `result_pending` together.
`store_result_receipt` / `record_receipt` commit the actual Telegram message ID,
timestamp, delivery=sent, answered_at, closed help state and done queue state in one
transaction. `hold_command` and polling updates cannot reopen a terminal result.
`stale_result_claim` waits five minutes before marking a stranded reservation
unknown; another live poller cannot immediately invalidate an active sender.
A late real receipt may resolve unknown. A sent receipt cannot be downgraded.

Only proven pre-send/Telegram rejection errors are retryable, up to the existing
bounded limit. Timeout, no positive integer receipt and interrupted send are
unknown and never replayed automatically. The intake notice has a separate
idempotency key and the same conservative error classification.

`review_result` retains evidence as `result_review` when delivery is disabled by
the existing cutoff, final text is absent, source verification fails, execution
ends without delivery, or a legacy brain reservation/receipt exists. A legacy
brain/sent receipt is preserved and the executor's prepared result stays in Room;
no duplicate owner reply is sent and no false no-taker notice follows. This is a
review requirement, not proof of delivery of the executor result. No migration,
historic command replay, fabricated receipt or live incident closure is performed.
`cancel_help` records explicit execution cancellation without claiming delivery.
Source-uncertain tasks still need the existing explicit owner confirmation.

## Current public facts versus personal memory

`external_facts` classifies the bounded current-facts routes (currency, weather,
news), preserving explicit personal recall. `ask_brain` fails closed for these
routes instead of searching old personal events. Normal help intake uses the
existing authorized Room executor. `fresh_facts_action` passes the persisted UTC request reference
time (stable across retries, not an observation timestamp), source/time/type requirements, and the `FRESH_FACTS_V1` final-note contract.
The owner's timezone is not inferred. The ordinary memory agent receives actual
UTC time and its existing configured local offset for relative-date interpretation.

`fresh_result` checks the executor-attested observation, not an independently
fetched live source. Its JSON requires answer, boolean available, timezone-aware
checked_at, and (when available) as_of, HTTPS source_url and rate_type. Checks and data must
be within 30 minutes **at delivery**, never future-dated. Only an explicit
rate_type=official NBU with HTTPS hostname exactly bank.gov.ua permits a daily
observation (up to 24 hours); cash/buy/sell and other sources do not get this exception.
Unavailable sources use the executor’s explicit unavailable result, without substituting
old memory. Telegram shows the answer and the validated source once; checking times
and source type remain in the original Room evidence, not in the Telegram message. Official, cash, buy and sell rates must be distinguished by the
executor. A malformed/stale result goes to review without owner delivery. There
is no arbitrary URL fetching, new network credential or paid lookup. This bounded
classifier is not a general natural-language fact verifier.

## Scoped diagnosis

Existing `room_task_history(task_id, room)` includes optional `voice_status` from
`voice_status_for_task`. It requires that the exact Room task was created by Vera,
has one voice_command ref, and matches that queue row's task ID. Other tasks and
rooms return null. It exposes only verification, routing, dispatch ACK, handoff
offer, accepted executor, execution/help/delivery states and real opaque receipt
and time. Unknown provider/model remain null. It does not expose queue listings,
source windows, private events, instructions, secrets or owner Telegram IDs.
Existing Room read authorization and redaction remain in place.

## Owner-facing completion

A Room done event is executor readiness and stays in the Room audit log. On the
Office board, mobile views, and owner task views a verified voice request stays
open until its linked executor delivery receipt is present. A definite retry
stays in progress; a missing/unknown receipt, exhausted retry, or review is
shown as needing verification. The non-executor legacy/cutoff paths and
ordinary tasks retain their previous status. Attested completions use their own
matched Room audit receipt, not the executor Telegram path. Delivery is never reattempted from
a dashboard read.

`load_voice_delivery` batches only rows created by Vera in the configured
help room with an exact command/task binding. The normal listener source must
pass the same guard, confidence and doubts criteria as the sender. For manual
confirmation the source ref needs its matching server-side Vera audit event.
`voice_delivery_phase` returns
display status, not receipt IDs, commands, source evidence, or Telegram user
identifiers. A forged binding cannot make a different row look delivered.

## Verification and release

Unit regressions first reproduce competing final, premature completion, false
closed and lost legacy result. Further cases cover source uncertainty, cutoff,
definite rejection vs timeout/no receipt, duplicate/restart, late hold, stale help,
freshness at delivery, personal recall, and cross-room diagnostic isolation.
PostgreSQL integration exercises handoff acceptance versus attempted brain claim,
parallel executor delivery, a poller during a live send, and late voice-worker
hold after the actual receipt. A passing mock test is not live Telegram delivery.
Release uses the existing code-only master CI process after exact-HEAD review;
unrelated blocked Office/Veranda PRs are excluded. Live health/version can be read
after deployment; a new real owner command is needed for a new live delivery
receipt, rather than replaying a historic command.

Opening Room messages retain the complete redacted request when next_action is
a shortened preview. The preview explicitly requires reading the opening message
before acting, so trailing owner constraints are not lost. Persisted request time
keeps the idempotent opening message body identical if the worker restarts after
Room commit but before queue acknowledgement.

`send_help_notice` uses separate per-phase reservations for escalation and reminder
notices. Acceptance is recorded in the queue without a Telegram notice. Timeout/no receipt never replays that phase; a proven rejection
may retry. Phase state reflects actual execution/dispatch facts, not a final
Telegram receipt. These keys never claim the executor final delivery key.

A second phase tracker waits for a live claimed notice; it cannot advance the
phase while the first sender may still return a definite rejection. Stranded
claims become unknown after five minutes without replay; real execution state
may then advance independently of the notice receipt. PostgreSQL covers the
concurrent-tracker / pre-send-rejection / successful-retry sequence.

### Parallel receiver: verified voice dispatch

For a real, owner-verified `help-vc-…` in the configured help Room, a dedicated
**authenticated Dot receiver** can call `room_task_handoff_accept(task_id,
receive_voice_dispatch=true)` as its first action on the existing `ready` wake.
Run a distinct handler per task ID instead of awaiting unrelated work in the
interactive root. This is an opt-in input on the existing tool, not a new
credential, route, daemon or permission. Without a receiver actually scheduled
on that first wake, **there is no acknowledgment and no time guarantee**.

The call waits up to six seconds between state checks for the genuine Vera
dispatch/offer. It writes one addressed ACK only when the command, verified
source, task, live Vera lease, sender and recipient match. The normal dispatcher
still makes the offer; only the ordinary gated accept returns a fenced lease.
`waiting_for_dispatch` or `waiting_for_offer` can be retried for that same ID.
`already_taken` is a no-op: no token, second worker, result or Telegram send.
Late wakes after a completed release return `already_completed` (executor state,
**not** proof of owner delivery); cancelled/blocked/recovery rows return
`not_runnable`. Neither state is retried.
`room_ack` only advances the inbox cursor. The owner sees the existing single
final through its existing delivery receipt, not these internal ACKs.

`receive_state` is the server-side check behind the opt-in receiver. It validates
source and addressability, records the deduplicated ACK, and classifies the task
state without granting a lease. Lease authority stays with the standard handoff.

A Dot client whose installed tool schema does not yet expose the boolean can call
`room_task_handoff_accept(task_id, session="voice-dispatch-fast")` instead.
Use this only on a genuine addressed voice-ready wake. The exact session label is
an explicit selector, not authentication; both forms use the same server-side
origin, actor, Room, dispatch and offer checks. Ordinary handoffs are unchanged.
Do not call both variants or invent an event just to measure the route.
