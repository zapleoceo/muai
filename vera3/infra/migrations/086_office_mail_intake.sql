-- 086: приём входящих в Офис — курсор потребителя, журнал сигналов, вид события ci_failed.
-- Только добавляет: две новые таблицы и расширенный список видов событий.
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS office_mail_cursor (
    consumer VARCHAR(64) PRIMARY KEY,
    last_event_id BIGINT NOT NULL,
    updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS office_mail_items (
    key VARCHAR(200) PRIMARY KEY,
    kind VARCHAR(16) NOT NULL,
    event_id BIGINT,
    source_key VARCHAR(200),
    decision VARCHAR(24) NOT NULL,
    reason TEXT,
    task_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    data JSONB,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_office_mail_items_at ON office_mail_items (created_at);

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
                   'offer_accepted', 'ci_failed')) NOT VALID;

COMMIT;

BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE room_task_events VALIDATE CONSTRAINT ck_room_task_events_kind;
INSERT INTO schema_migrations (version, note)
VALUES ('086_office_mail_intake', 'office intake cursor + items, ci_failed task event kind')
ON CONFLICT (version) DO NOTHING;
COMMIT;
