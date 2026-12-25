-- Откат 140. Сначала вернуть прежний код: новый без таблицы отвечает на вход 503.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
DROP TABLE IF EXISTS telegram_login_redemptions;
DELETE FROM schema_migrations WHERE version = '140_telegram_login_redemptions';
COMMIT;
