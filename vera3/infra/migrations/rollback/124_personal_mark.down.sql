-- Откат 124. Сначала верните прежний код: новый читает колонку personal.
-- Решения владельца (снятые и поставленные вручную отметки) при откате теряются.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE inbox_items DROP COLUMN IF EXISTS personal;
ALTER TABLE room_tasks DROP COLUMN IF EXISTS personal;
DELETE FROM schema_migrations WHERE version = '124_personal_mark';
COMMIT;
