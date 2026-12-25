-- Откат 146. Только снимает индексы; данные не меняются, код от индексов не зависит
-- (метки сессий останутся верными, но снова будут читаться проходом по room_messages).

\set ON_ERROR_STOP on
SET lock_timeout = '5min';
DROP INDEX CONCURRENTLY IF EXISTS ix_room_messages_agent_session;
DROP INDEX CONCURRENTLY IF EXISTS ix_room_messages_session_agent;
DELETE FROM schema_migrations WHERE version = '146_room_messages_label_indexes';
