-- Откат 146. Сначала вернуть прежний код: новый без таблицы отвечает 503. Список закрытых входов теряется.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
DROP TABLE IF EXISTS closed_sessions;
DELETE FROM schema_migrations WHERE version = '146_closed_sessions';
COMMIT;
