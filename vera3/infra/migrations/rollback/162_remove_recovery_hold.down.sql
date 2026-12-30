\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE room_tasks ADD COLUMN IF NOT EXISTS recovery_hold BOOLEAN NOT NULL DEFAULT false;
DELETE FROM schema_migrations WHERE version = '162_remove_recovery_hold';
COMMIT;
