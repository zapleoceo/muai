-- Откат 134. Только снимает индексы; данные не меняются, код от индексов не зависит.

\set ON_ERROR_STOP on
SET lock_timeout = '5s';
DROP INDEX CONCURRENTLY IF EXISTS ix_room_tasks_room_status;
DROP INDEX CONCURRENTLY IF EXISTS ix_room_tasks_holder;
DROP INDEX CONCURRENTLY IF EXISTS ix_room_tasks_project;
DROP INDEX CONCURRENTLY IF EXISTS ix_room_tasks_waiting_until;
DELETE FROM schema_migrations WHERE version = '134_room_tasks_indexes';
