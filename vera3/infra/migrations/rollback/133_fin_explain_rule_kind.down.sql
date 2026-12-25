-- Откат 133. Сначала верните прежний код: новый пишет эту колонку.
-- Правила с видом операции становятся архивными: без колонки прежний код применял бы их к любому виду.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
UPDATE fin_explain_rules SET archived = true WHERE op_type IS NOT NULL AND NOT archived;
ALTER TABLE fin_explain_rules DROP COLUMN IF EXISTS op_type;
DELETE FROM schema_migrations WHERE version = '133_fin_explain_rule_kind';
COMMIT;
