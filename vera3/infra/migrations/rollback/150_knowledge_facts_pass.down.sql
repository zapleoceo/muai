-- Откат 150, после возврата прежнего кода. Отклонённые кандидаты становятся superseded: прежний код такого
-- состояния не знает. Кто решал и к какому запуску относится кандидат, теряется: перед откатом нужна копия knowledge_facts.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
UPDATE knowledge_facts SET status = 'superseded' WHERE status = 'rejected';
ALTER TABLE knowledge_facts DROP CONSTRAINT IF EXISTS knowledge_facts_status_check;
ALTER TABLE knowledge_facts ADD CONSTRAINT knowledge_facts_status_check
    CHECK (status IN ('proposed', 'confirmed', 'disputed', 'superseded', 'retracted'));
ALTER TABLE knowledge_facts DROP COLUMN IF EXISTS rule, DROP COLUMN IF EXISTS run_id, DROP COLUMN IF EXISTS replaced_by,
    DROP COLUMN IF EXISTS question_key, DROP COLUMN IF EXISTS question_revision,
    DROP COLUMN IF EXISTS verdict, DROP COLUMN IF EXISTS reviewed_by, DROP COLUMN IF EXISTS reviewed_at;
ALTER TABLE knowledge_events DROP COLUMN IF EXISTS facts_rule, DROP COLUMN IF EXISTS facts_seq,
    DROP COLUMN IF EXISTS facts_run;
DROP TABLE IF EXISTS knowledge_fact_runs;
DELETE FROM schema_migrations WHERE version = '150_knowledge_facts_pass';
COMMIT;
