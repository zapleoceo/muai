-- Run via scripts/apply_migration.sh outside a transaction (as in 089).
\set ON_ERROR_STOP on
SET lock_timeout = '5s';

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_room_messages_task
  ON room_messages (room, task_id, id) WHERE task_id IS NOT NULL;
