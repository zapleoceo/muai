\set ON_ERROR_STOP on
SET lock_timeout = '5s';
DROP INDEX CONCURRENTLY IF EXISTS ix_events_tg_group_authors;
DROP INDEX CONCURRENTLY IF EXISTS ix_room_task_events_agent_session_at;
DROP INDEX CONCURRENTLY IF EXISTS ix_events_triage_unfinished;
DELETE FROM schema_migrations WHERE version = '163_slow_query_indexes';
