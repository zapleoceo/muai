-- Online indexes for the monitor, session activity and historical chat authors.
-- No BEGIN: apply_migration.sh repairs interrupted CONCURRENTLY builds.
\set ON_ERROR_STOP on
SET lock_timeout = '5s';
SET statement_timeout = 0;

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_events_triage_unfinished
    ON events (triage_status)
    WHERE triage_status IN ('pending', 'processing', 'error', 'media_pending');

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_room_task_events_agent_session_at
    ON room_task_events (agent, session, at);

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_events_tg_group_authors
    ON events ((metadata->>'chat_type'), (metadata->>'chat_id'), (metadata->>'sender_id'))
    WHERE source = 'telegram';
