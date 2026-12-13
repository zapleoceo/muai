-- 076 (Офис v2 E4): боевые оферы и CAS office_accept — блок контракта e0-1
-- (infra/sql/office_v2_e0_contract.sql) дословно плюс виды событий:
--   * office_offers — офер задачи исполнителю; не больше одного accepted на
--     (room, task_id, offer_epoch); accepted ⇔ accepted_fencing.
--   * room_task_events.kind — offer_sent, offer_declined, offer_expired, offer_withdrawn,
--     offer_accepted (docs/office-ports.md, словарь событий E3/E4).
-- Новая пустая таблица и расширение CHECK; данные не меняются. Идемпотентна.
-- Применять ДО выкладки кода (scripts/apply_migration.sh), после бэкапа и после 075;
-- старый код таблицу не читает, новые виды событий пишет только флаг канарейки.

\set ON_ERROR_STOP on

BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS office_offers (
    offer_id         VARCHAR(64)  PRIMARY KEY,
    room             VARCHAR(64)  NOT NULL,
    task_id          VARCHAR(128) NOT NULL,
    executor_id      VARCHAR(64)  NOT NULL REFERENCES office_executors (executor_id),
    round            SMALLINT     NOT NULL CHECK (round >= 1),
    offer_epoch      BIGINT       NOT NULL,
    state            VARCHAR(16)  NOT NULL DEFAULT 'sent'
        CHECK (state IN ('sent', 'accepted', 'declined', 'expired', 'withdrawn')),
    reason           VARCHAR(32),
    accepted_fencing BIGINT,
    sent_at          TIMESTAMP    NOT NULL DEFAULT now(),
    expires_at       TIMESTAMP    NOT NULL,
    answered_at      TIMESTAMP,
    FOREIGN KEY (room, task_id) REFERENCES room_tasks (room, task_id),
    CHECK ((state = 'accepted') = (accepted_fencing IS NOT NULL))
);
-- не больше одного принятого офера на задачу и эпоху офера
CREATE UNIQUE INDEX IF NOT EXISTS uq_office_offers_accepted
    ON office_offers (room, task_id, offer_epoch) WHERE state = 'accepted';
CREATE INDEX IF NOT EXISTS ix_office_offers_open ON office_offers (executor_id, state, expires_at);
CREATE INDEX IF NOT EXISTS ix_office_offers_task ON office_offers (room, task_id, offer_epoch);

COMMIT;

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
                   'offer_accepted')) NOT VALID;

COMMIT;

BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE room_task_events VALIDATE CONSTRAINT ck_room_task_events_kind;
INSERT INTO schema_migrations (version, note)
VALUES ('076_office_offers', 'office_offers (e0-1 block) + offer_* task event kinds')
ON CONFLICT (version) DO NOTHING;
COMMIT;
