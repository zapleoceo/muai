# Ordinary Office closure notices

Migration 065_office_notice.sql installs an insert-only trigger for *future* ordinary
done events in the main room. It does not read old completions into the outbox;
voice/help or receipt-bearing completions stay with their existing sender. No
message body is prepared until the owner coordinator verifies the outcome.

Rollout: check database health and normal recovery readiness. Apply migration
065 through the documented migration runner. Release with the optional sender
off. Confirm the legacy ordinary notifier is no longer sending. Set
OFFICE_NOTICE_CUTOVER_UTC to the current timestamp from the production database clock, never a past date,
and recreate only the production bot via the regular deployment procedure.

After a new completion, the coordinator uses room_closure_notice, verifies
the result, checks previous Telegram delivery, checks quiet hours and passes
a short result and verification instructions in Ukrainian. If already sent,
do not allow. A new permit lasts ten minutes. Hold revokes an unclaimed
permit. A report is immutable. No recipient or Telegram credentials are
supplied in a tool call. Only the configured owner can receive the report.

manage_notice handles status, allow and hold. claim_notice uses a committed
reservation before the external call; concurrent replicas cannot claim it.
settle_notice records a positive Telegram message ID or a non-delivered state.
A lost response, process crash after claim, missing receipt, and an uncertain
send are never retried automatically; inspect the real owner chat. A definitive
rejection requires a fresh manual permit after its cause is fixed; at most three attempts total. No replay
of old tasks after restart or reconfiguration.

notice_cutover is disabled unless an explicit timezone-aware cutoff exists.
send_next_notice sends at most one closure. notice_loop invokes it using the
existing owner-only transport. Validate one real closure, one physical message
in the owner chat and its matching receipt before declaring the rollout live.

## Coordinator route using the existing Room connection

Migration 066_office_notice_room_permits.sql adds a per-row watermark. It
does not authorize a send. The bot imports Room approvals only if
`OFFICE_NOTICE_ROOM_PERMITS=1` **and** the separate explicit future cutoff
is configured. Do not enable this in parallel with an existing ordinary
closure notifier or with the coordinator calling `room_closure_notice allow`.

After independently checking the actual result, prior sends/receipts and
quiet hours, the coordinator can publish a single `room_post` in `main`:
recipient label `office-closure-sender`, exact `task_id`, `status=request`,
no reply link, and `message_id=office-closure-permit-v1-<done-event-id>-<next-attempt>-<receipt-key>`.
Use a stable receipt key of 8–32 lowercase alphanumerics for that specific
verification. Use the same request key and payload on an ambiguous Room
post result; the Room post is idempotent.

Body starts with `OFFICE_CLOSURE_PERMIT_V1` and a newline, then one JSON
object with exactly the string keys `result`, `check`, `start`, `spent`
and `allow_until`. Copy into these fields only the concise Ukrainian
summary and evidence pointers the agents are already allowed to see.
Room addressing is not private: no credentials, contacts, private records,
or unrelated personal data. Use a public PR URL or a short SHA, not full
digest/token-like strings. The deadline is ISO 8601 with timezone, no more
than ten minutes after publication and no later than the end of the current
allowed send window. Do not post during quiet hours or when prior delivery
is already verified or its outcome is unknown.

Only the authenticated Dot coordinator can publish to the reserved channel.
Posting records the approval in the Room; it does not deliver to Telegram.
The bot independently checks author, exact task and latest done event,
cutover, expiry, voice/help/attested exclusions and attempt number. The
watermark prevents reimporting the same approval or any approval preceding a
manual hold. Concurrent importers and senders use the same outbox row lock.
The report remains immutable, and only the existing configured private owner
destination is used. Read the event ID, attempt count, state and actual
Telegram message ID in the existing Dot-only `room_task_history` receipt
field `ordinary_notice`. A Room post ID is not a Telegram receipt.

For rollout: deploy code with both sender switches off, apply 066, check
the coordinator can read the new receipt field, configure the existing
coordinator to publish approvals only (no second sender), then use a fresh
production DB-clock cutoff and enable Room approval import on the same bot.
Validate precisely one genuine new closure; no synthetic production reports
and no replay.

Code boundaries: `reserved_room_permit` and `parse_room_permit` validate the
address and parse a `RoomPermit` at ingress. `import_room_permits` consumes the
auditable record. `notice_once` joins import and send; `room_permits_enabled`
is the independent switch. `notice_status` returns only the receipt metadata.
