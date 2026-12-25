-- Откат 143. Сначала вернуть прежний код: новый пишет колонку path.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE mcp_request_log DROP COLUMN IF EXISTS path;
DELETE FROM schema_migrations WHERE version = '143_mcp_request_log_path';
COMMIT;
