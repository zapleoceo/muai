-- 150: проход разбора фактов по истории и решение о кандидате (docs/knowledge-wiki.md, «Пилот правил»).
--   knowledge_fact_runs — запуски прохода: правило, сколько событий просили, где курсор, итоги. Текста нет.
--   knowledge_events    — каким правилом и на какой мутации событие разобрано: смена любого из них вернёт его в проход.
--   knowledge_facts     — правило и запуск, каким запуском заменён, вопрос, на который это ответ, решение по кандидату; состояние rejected.
--     verdict хранится отдельно от status: правка события сменит состояние, а решение для точности останется.
-- Сама ничего не включает: проход запускают вручную, scripts/knowledge_facts_pilot.py.
-- breaks-previous-ok: список состояний только расширяется, прошлый код пишет и читает прежние значения
--
-- Накат: scripts/apply_migration.sh infra/migrations/150_knowledge_facts_pass.sql ДО выкладки кода (после 129):
-- Wiki читает новые столбцы.
-- Откат: сначала вернуть код, затем infra/migrations/rollback/150_knowledge_facts_pass.down.sql.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS knowledge_fact_runs (
    id          BIGSERIAL   PRIMARY KEY,
    rule        VARCHAR(40) NOT NULL,
    asked       INTEGER     NOT NULL CHECK (asked > 0),
    from_id     BIGINT      NOT NULL,                 -- events.id, с которого запуск пошёл вниз
    next_id     BIGINT      NOT NULL,                 -- курсор: разбирать отсюда и старше; 0 — история кончилась
    counts      JSONB       NOT NULL DEFAULT '{}',
    started_at  TIMESTAMP   NOT NULL,
    finished_at TIMESTAMP,
    undone_at   TIMESTAMP                             -- запуск отменён, его курсор не действует
);

ALTER TABLE knowledge_events ADD COLUMN IF NOT EXISTS facts_rule VARCHAR(40);
ALTER TABLE knowledge_events ADD COLUMN IF NOT EXISTS facts_seq INTEGER;
ALTER TABLE knowledge_events ADD COLUMN IF NOT EXISTS facts_run BIGINT;

ALTER TABLE knowledge_facts ADD COLUMN IF NOT EXISTS rule VARCHAR(40);
ALTER TABLE knowledge_facts ADD COLUMN IF NOT EXISTS run_id BIGINT;
ALTER TABLE knowledge_facts ADD COLUMN IF NOT EXISTS replaced_by BIGINT;
ALTER TABLE knowledge_facts ADD COLUMN IF NOT EXISTS question_key VARCHAR(32);
ALTER TABLE knowledge_facts ADD COLUMN IF NOT EXISTS question_revision VARCHAR(64);
ALTER TABLE knowledge_facts ADD COLUMN IF NOT EXISTS verdict VARCHAR(12);
ALTER TABLE knowledge_facts ADD COLUMN IF NOT EXISTS reviewed_by VARCHAR(80);
ALTER TABLE knowledge_facts ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMP;
ALTER TABLE knowledge_facts DROP CONSTRAINT IF EXISTS knowledge_facts_status_check;
ALTER TABLE knowledge_facts ADD CONSTRAINT knowledge_facts_status_check
    CHECK (status IN ('proposed', 'confirmed', 'disputed', 'rejected', 'superseded', 'retracted'));

COMMIT;
