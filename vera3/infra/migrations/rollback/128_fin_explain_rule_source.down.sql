-- Откат 128. Сначала верните прежний код: новый читает эти колонки.
-- Правила из ответов владельца не удаляются: они становятся архивными, чтобы прежний код не применял их как
-- правила по подстроке. Ссылка на ответ, версия, дата и отзыв при откате теряются.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
UPDATE fin_explain_rules SET archived = true WHERE source_ref IS NOT NULL AND NOT archived;
DROP INDEX IF EXISTS ux_fin_explain_rules_source;
DROP INDEX IF EXISTS ux_fin_explain_rules_live;
DROP INDEX IF EXISTS ux_fin_explain_rules_version;
ALTER TABLE fin_explain_rules
    DROP COLUMN IF EXISTS exact,
    DROP COLUMN IF EXISTS account_id,
    DROP COLUMN IF EXISTS rule_key,
    DROP COLUMN IF EXISTS version,
    DROP COLUMN IF EXISTS source_ref,
    DROP COLUMN IF EXISTS answered_at,
    DROP COLUMN IF EXISTS superseded_by,
    DROP COLUMN IF EXISTS revoked_at;
DELETE FROM schema_migrations WHERE version = '128_fin_explain_rule_source';
COMMIT;
