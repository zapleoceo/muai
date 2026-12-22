-- Run via scripts/apply_migration.sh outside a transaction (as in 089).
\set ON_ERROR_STOP on
SET lock_timeout = '5s';

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_events_received_id
  ON events (received_at, id);
