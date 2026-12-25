-- Откат 136. Список писем в карантине теряется (сами письма остаются в Gmail). Код возвращать не обязательно:
-- без таблицы битое письмо снова держит курсор ящика, как до 136.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
DROP TABLE IF EXISTS gmail_quarantine;
DELETE FROM schema_migrations WHERE version = '136_gmail_quarantine';
COMMIT;
