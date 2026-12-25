-- Откат 141. Только снимает индексы; данные не меняются, код от индексов не зависит
-- (подбор останется верным, но снова будет читать реестр целиком).

\set ON_ERROR_STOP on
SET lock_timeout = '5min';
DROP INDEX CONCURRENTLY IF EXISTS ix_office_executors_ready_until;
DROP INDEX CONCURRENTLY IF EXISTS ix_office_access_results_live;
DELETE FROM schema_migrations WHERE version = '141_office_registry_live_indexes';
