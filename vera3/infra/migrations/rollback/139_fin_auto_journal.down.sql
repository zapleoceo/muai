-- Откат 139. Сначала верните прежний код: новый пишет журнал и читает narrowed.
-- Объяснения, которые код записал сам по правилам из ответов, снимаются: прежний код такие операции не объяснял.
-- Ручные правки владельца остаются.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
DELETE FROM fin_explanations WHERE explained_by = 'owner_rule' AND NOT edited_by_owner;
DROP TABLE IF EXISTS fin_auto_journal;
ALTER TABLE fin_explain_rules DROP COLUMN IF EXISTS narrowed;
DELETE FROM schema_migrations WHERE version = '139_fin_auto_journal';
COMMIT;
