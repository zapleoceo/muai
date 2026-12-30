-- destructive-ok: Owner task muai-owner-question-does-not-expire-in-two-hours-20261230 explicitly removes this obsolete barrier.
-- breaks-previous-ok: Apply only after all services run the code without this column; restore the column before code rollback.
-- deferred-until: 2027-01-06
-- Remove the redundant manual recovery pickup barrier. Existing waits and questions stay intact.
-- Rollback: infra/migrations/rollback/163_remove_recovery_hold.down.sql.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE room_tasks DROP COLUMN IF EXISTS recovery_hold;
INSERT INTO schema_migrations (version, note)
VALUES ('163_remove_recovery_hold', 'Remove the manual recovery pickup barrier')
ON CONFLICT (version) DO NOTHING;
COMMIT;
