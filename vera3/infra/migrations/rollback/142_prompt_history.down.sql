-- Откат 142. Сначала вернуть прежний код: новый без таблицы не сохраняет правки промптов.
-- Действующие тексты остаются в console_studio_items, прежние теряются.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
DROP TABLE IF EXISTS console_prompt_history;
DELETE FROM schema_migrations WHERE version = '142_prompt_history';
COMMIT;
