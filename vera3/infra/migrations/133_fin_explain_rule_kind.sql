-- 133: вид операции у правила владельца (Финансист, F8). Только добавляет колонку, идемпотентна.
--
-- Правило из ответа о покупке по карте не объясняет перевод с тем же именем, и наоборот: op_type хранит вид операции,
-- о которой владелец ответил (fin_transactions.op_type). NULL — прежнее правило, оно работает для любого вида.
-- Записанные правила не меняются.
-- Накат: scripts/apply_migration.sh infra/migrations/133_fin_explain_rule_kind.sql (после 128).
-- Откат: infra/migrations/rollback/133_fin_explain_rule_kind.down.sql (сначала вернуть прежний код).

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE fin_explain_rules ADD COLUMN IF NOT EXISTS op_type VARCHAR(32);
COMMIT;
