-- Откат 131. Сначала верните прежний код: новый читает эти строки.
-- Имена удалённых регистраций при откате теряются, на экранах снова будут метки сессий.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
DELETE FROM console_studio_items WHERE kind = 'executor_name';
DELETE FROM schema_migrations WHERE version = '131_executor_names';
COMMIT;
