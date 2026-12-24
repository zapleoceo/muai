BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE room_task_events DROP CONSTRAINT IF EXISTS ck_room_task_events_kind;
ALTER TABLE room_task_events ADD CONSTRAINT ck_room_task_events_kind
    CHECK (kind IN ('created', 'claimed', 'progress', 'heartbeat', 'paused', 'resumed',
                   'review', 'blocked', 'unblocked', 'question', 'answered', 'ack_answer',
                   'handoff_offer', 'handoff_accept', 'released', 'done', 'lease_expired',
                   'watchdog_action', 'waiting', 'delegated_attestation',
                   'metadata_updated', 'cancelled',
                   'recovered', 'start_approved', 'wait_resolved', 'rebind',
                   'run_unverified', 'question_closed',
                   'offer_sent', 'offer_declined', 'offer_expired', 'offer_withdrawn',
                   'offer_accepted', 'ci_failed',
                   'qa_required', 'qa_submitted', 'qa_running', 'qa_fallback', 'qa_passed', 'qa_rejected', 'qa_deployed')) NOT VALID;

COMMIT;

BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE room_task_events VALIDATE CONSTRAINT ck_room_task_events_kind;
INSERT INTO schema_migrations (version, note)
VALUES ('118_room_qa', 'development review and deployment receipts')
ON CONFLICT (version) DO NOTHING;
COMMIT;
