# Ordinary Office closure notices

Migration 065_office_notice.sql installs an insert-only trigger for *future* ordinary
done events in the main room. It does not read old completions into the outbox;
voice/help or receipt-bearing completions stay with their existing sender.

## Executor result and evidence

For a completed task the closing executor passes `owner_result` to `room_task_release`.
Write one to three short sentences explaining what changed, where, and why it matters.
Include a check only if the change is hard to find. For example, “В карточке
задачи теперь можно прочитать письмо, не открывая почту. Нажмите «Исходник».”
The `owner_result_text` validator rejects empty, technical, secret-bearing
or overlong messages. Keep technical evidence including release URLs, versions,
CI runs and production checks in `note`. The same immutable done event stores
the two fields separately in `data.owner_result` and `text`. Existing clients
can still close a task without supplying the optional field.

A voice request (`help-…`) is reported apart from these rules: its sender
delivers `owner_result` as the promised answer. The technical `note` is never
sent. See [voice-preliminary.md](voice-preliminary.md).

## Delivery

The bot reports closures by the rules of [owner-mail.md](owner-mail.md): a card ordered by the
owner himself gets its own message, by day at once and at night after 08:00. Every other closure
is one line of the morning digest. The quiet hours are 22:00–08:00 of the owner's time.

States of `office_notice` after migration 144: `pending` (new), `digest` (waits for the morning),
`queued` (handed over, `mail_key` names the outgoing message), `closed` (not to be sent, see
`reason`). Before the migration closures wait in `pending`, nothing is sent and nothing is lost.
Migration 144 closes what had piled up before the first start of the new bot.

A report released by the coordinator (`ready` with a live permit) is an answer to a request of
the owner and goes out at once. An unsent automatic report of an older version (`ready` without a
permit) returns to `pending` and follows the rules above.

## Initial installation and legacy reports

Rollout: check database health and normal recovery readiness. Apply migration
065 through the documented migration runner. Release with the optional sender
off. Confirm the legacy ordinary notifier is no longer sending. Set
OFFICE_NOTICE_CUTOVER_UTC to the current timestamp from the production database clock, never a past date,
and recreate only the production bot via the regular deployment procedure.

Only when the owner explicitly asks for an individual report, the coordinator
checks evidence and prior delivery. Pass the exact executor
text via `room_closure_notice`. A different approval text is refused. For a
legacy event without that field the coordinator may supply verified wording.
No report is generated from progress, timing, costs or technical notes.
If already sent,
do not allow. A new permit lasts ten minutes. Hold revokes an unclaimed
permit and keeps the closure out of the digest. A report is immutable. No recipient or Telegram credentials are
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
existing owner-only transport. Only validate delivery in the owner chat when a report was explicitly requested.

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
report explicitly requested by the owner, submit this command using `room_post`: `room=main`,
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
`verified_at`, `allow_until`. The result is plain text in the owner's language.
The remaining legacy fields are retained for wire compatibility. Their contents
are not appended to the message. Keep links and evidence in the card. `verified_at` is the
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

The route on request remains for explicitly selected prior events. Do not
issue a second report in response to a new automatic closure. Check the
receipt for the exact event. A rejected attempt requires inspection, and
unknown or sent events must never be retried automatically.

Code boundaries: `reserved_room_permit` identifies the explicit reserved
command, `parse_room_permit` validates its `RoomPermit` values,
`private_permit_cutover` reads the opt-in, and `stage_room_permit` performs only
the private database authorization. `notice_status` returns receipt metadata.
