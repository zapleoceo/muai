-- Откат 132. Записи расчёта теряются. Код возвращать не обязательно: без таблицы он пишет только
-- предупреждение в журнал, расчёт и такт не меняются.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
DROP TABLE IF EXISTS office_broker_scale_log;
DELETE FROM schema_migrations WHERE version = '132_broker_scale_log';
COMMIT;
