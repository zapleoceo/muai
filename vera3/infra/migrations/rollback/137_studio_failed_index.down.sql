-- Откат 137. Только снимает индекс; данные не меняются, код от индекса не зависит.

\set ON_ERROR_STOP on
SET lock_timeout = '5s';
DROP INDEX CONCURRENTLY IF EXISTS ix_studio_failed;
DELETE FROM schema_migrations WHERE version = '137_studio_failed_index';
