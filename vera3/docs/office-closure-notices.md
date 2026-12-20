# Ordinary Office closure notices

Migration 065_office_notice.sql installs an insert-only trigger for *future* ordinary
done events in the main room. It does not read old completions into the outbox;
voice/help or receipt-bearing completions stay with their existing sender.

## Automatic delivery

Every ordinary main-room release to done calls `queue_closure_report` after
flushing the event. In the same transaction `prepare_automatic_notice` promotes
only the matching fresh pending row to ready, without a deadline. The owner
gets the task title, a short redacted result, the closing session or agent,
the first recorded claim in UTC+7 and a link to the original card. If a
closure note contains only technical details, the report tries the most recent
progress entry. If both are empty, it says the result was not described.

Telegram links the card number in the report heading. A card without a
numeric inbox number uses the link label «Карточка». The plain-text fallback
puts the same URL beside the label in the heading. The sender uses
`render_closure_notice` to relocate a matching footer link in an ordinary report
queued by an older version. The stored report and its delivery receipt remain
tied to the same closure event.

The elapsed interval includes waiting. An executor can report a known total
on its own line in the closing note, for example `Фактические затраты: 0,024 USD`.
The report attributes that amount to the executor. If the declaration is absent,
ambiguous or missing its currency, the report says no recorded cost is available.
It never reads an amount from the title, earlier notes or a quoted code block.
The executor adapter sends task_id on submission but does not forward usage
events to Room. Studio job labels contain source, agent and version. A numeric
usage_log.event_id refers to a memory event and cannot identify an Office charge.
Legacy manually prepared reports keep their original permit and accounting
fields for immutable retries.

The existing bot picks up the report on its next pass, including at night.
No coordinator action, approval or quiet-hours check is required. A ready row
with a NULL permit_until and zero attempts is automatic. A timed permit still
expires normally. Legacy hold/allow commands cannot change an automatic
ready row. A rollback cancels the closure and its report together.
There is no historical pending sweep, schema change or second sender.

For a staged deployment upgrade the bot and Room services together. An older
bot leaves automatic rows ready until upgraded. Keep the existing production
cutover unchanged. Check ordinary_notice for sent and a positive message_id.

## Initial installation and legacy reports

Rollout: check database health and normal recovery readiness. Apply migration
065 through the documented migration runner. Release with the optional sender
off. Confirm the legacy ordinary notifier is no longer sending. Set
OFFICE_NOTICE_CUTOVER_UTC to the current timestamp from the production database clock, never a past date,
and recreate only the production bot via the regular deployment procedure.

For an individual legacy pending event the coordinator can use room_closure_notice,
verify the result, check previous Telegram delivery and pass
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

## Legacy private coordinator command through the existing Room connection

Migration 066_office_notice_room_permits.sql adds a watermark and a private
permit journal. It stores an opaque request ID, verification time, event ID
and a payload fingerprint; the report is only in the existing private outbox.
No message or report enters Room history, search, dashboards, inbox, push,
or PostgreSQL Room notifications. Logs and responses do not include the report.

The existing `room_post` publishes ordinary posts unchanged. One documented,
reserved command is recognized by the authenticated server, only if
`OFFICE_NOTICE_ROOM_PERMITS=1` in the MCP service and the same explicit
`OFFICE_NOTICE_CUTOVER_UTC` has been configured as in the bot. This command
authorizes one specific send via the existing private owner transport; it does
not send from the MCP server and grants no new access to any other agent.

After independently checking the actual result and prior delivery for an
individual legacy report, submit this command using `room_post`: `room=main`,
`to=office-closure-sender`, exact `task_id`, `status=request`, no reply link,
and `message_id=office-closure-permit-v1-<done-event-id>-<next-attempt>-<receipt-key>`.
The key is 8–32 lowercase alphanumerics, stable for that verified request.
Retry an ambiguous *permit* request with the identical ID and body only; it
never extends expiry. The response has `private_permit` rather than a Room
message and is not a Telegram receipt. The envelope marker is reserved even
when the label and request ID are missing, misspelled or quoted: malformed
private payloads are rejected, never treated as ordinary posts.

The body starts with `OFFICE_CLOSURE_PERMIT_V1` and a newline, followed by one
JSON object with exactly the string keys `result`, `check`, `start`, `spent`,
`verified_at`, `allow_until`. Report fields are the concise verified Ukrainian
summary and authorized evidence pointers, never credentials. Use a link or
short SHA instead of a full digest/token-like value. `verified_at` is the
coordinator's actual verification time, no earlier than the closure; both
times have timezone. `allow_until` is no more than ten minutes after
verification. Do not authorize if previously sent or unknown.

The server independently checks authenticated Dot principal, exact task and
latest ordinary done event after cutoff, voice/help/delegated exclusions,
window, and next attempt. A manual hold revokes an unsent permit; neither a
same-ID retry nor an older verification with a different ID can resurrect it.
The report and request fingerprint are immutable, and concurrent replicas
share the database row lock. The bot repeats the exact event and receipt/attestation
exclusions at claim, rechecks expiry before sending, and uses the same private
destination. Holds act before claim only; once marked sending, an external
effect may already be in progress and must be checked by receipt. `room_task_history`
returns only event ID, state, attempt count and positive Telegram message ID
in the Dot-only `ordinary_notice` receipt. Never replay uncertain effects.

The legacy route remains for explicitly selected prior events. Do not
issue a second report in response to a new automatic closure. Check the
receipt for the exact event. A rejected attempt requires inspection, and
unknown or sent events must never be retried automatically.

Code boundaries: `reserved_room_permit` identifies the explicit reserved
command, `parse_room_permit` validates its `RoomPermit` values,
`private_permit_cutover` reads the opt-in, and `stage_room_permit` performs only
the private database authorization. `notice_status` returns receipt metadata.
