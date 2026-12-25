-- Откат 139. Сначала верните прежний код: новый пишет журнал и читает auto_from.
-- Объяснения, которые код записал сам (по правилам из ответов и без них), снимаются с отметкой rolled_back в журнале,
-- это не отмена владельца: прежний код такие
-- операции не объяснял. Ручные правки владельца остаются.
-- Журнал с отменами владельца и его решения о счетах (narrowed) остаются в базе: прежний код их не читает, а повторный
-- накат снова учитывает. Момент начала (auto_from) при повторном накате новый: операции до него сами не объясняются.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
WITH gone AS (
    DELETE FROM fin_explanations WHERE explained_by IN ('owner_rule', 'code') AND NOT edited_by_owner
    RETURNING tx_id, rule, explanation
)
INSERT INTO fin_auto_journal (tx_id, rule, action, explanation) SELECT tx_id, rule, 'rolled_back', explanation FROM gone;
-- Прежний код пишет правила без narrowed: они остаются на счёте ответа, как и до 139.
ALTER TABLE fin_explain_rules ALTER COLUMN narrowed SET DEFAULT true;
ALTER TABLE fin_explain_rules DROP COLUMN IF EXISTS auto_from;
DELETE FROM schema_migrations WHERE version = '139_fin_auto_journal';
COMMIT;
