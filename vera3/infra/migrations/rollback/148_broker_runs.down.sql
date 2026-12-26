-- Откат 148. Сначала вернуть прежний код: новый без таблиц не ставит прогоны.
-- След прогонов остаётся в журнале карточек, паузы теряются.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
DROP TABLE IF EXISTS office_broker_runs;
DROP TABLE IF EXISTS office_broker_pauses;
DELETE FROM schema_migrations WHERE version = '148_broker_runs';
COMMIT;
