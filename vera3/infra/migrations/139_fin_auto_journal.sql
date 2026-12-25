-- 139: правила владельца применяются сами, с журналом и отменой (Финансист, FIN-07, решение владельца 25.12).
-- Только добавляет, идемпотентна. fin_transactions не меняется, записанные объяснения не меняются.
--
-- fin_explain_rules.narrowed — владелец сузил правило до счёта из ответа. По умолчанию false: правило действует на
-- любой свой счёт. fin_auto_journal — журнал того, что код записал сам: применение, отмена владельцем, снятие при
-- отзыве правила. Отменённое владельцем по той же операции и тому же правилу код больше не применяет.
-- Накат: scripts/apply_migration.sh infra/migrations/139_fin_auto_journal.sql (после 133).
-- Откат: infra/migrations/rollback/139_fin_auto_journal.down.sql (сначала вернуть прежний код).

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE fin_explain_rules ADD COLUMN IF NOT EXISTS narrowed BOOLEAN NOT NULL DEFAULT false;

CREATE TABLE IF NOT EXISTS fin_auto_journal (
    id           BIGSERIAL    PRIMARY KEY,
    tx_id        BIGINT       NOT NULL REFERENCES fin_transactions(id) ON DELETE CASCADE,
    rule         VARCHAR(64)  NOT NULL,             -- owner_rule:<id>
    action       VARCHAR(16)  NOT NULL,             -- applied | undone | revoked
    explanation  TEXT,
    run_id       VARCHAR(36),
    at           TIMESTAMP    NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),
    CONSTRAINT ck_fin_auto_journal_action CHECK (action IN ('applied', 'undone', 'revoked'))
);
CREATE INDEX IF NOT EXISTS ix_fin_auto_journal_tx ON fin_auto_journal (tx_id, rule);
CREATE INDEX IF NOT EXISTS ix_fin_auto_journal_at ON fin_auto_journal (at DESC);

COMMIT;
