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
