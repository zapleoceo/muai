-- 139: правила владельца применяются сами, с журналом и отменой (Финансист, FIN-07, решение владельца 25.12).
-- Только добавляет, идемпотентна. fin_transactions, записанные объяснения и прежние ответы не меняются.
--
-- fin_explain_rules.narrowed — правило только для счёта из ответа. Прежние правила остаются на своём счёте (true),
-- новые действуют на любой свой счёт (false).
-- fin_explain_rules.auto_from — раньше этого момента правило само ничего не записывает. У прежних правил это накат.
-- fin_auto_journal — журнал того, что код записал сам: применение, отмена владельцем, снятие при отзыве или сужении
-- правила. Операцию с отменой код сам больше не объясняет.
-- Накат: scripts/apply_migration.sh infra/migrations/139_fin_auto_journal.sql (после 133).
-- Откат: infra/migrations/rollback/139_fin_auto_journal.down.sql (сначала вернуть прежний код).

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

-- Значение по умолчанию в ADD COLUMN получают прежние строки; повторный накат колонку и решения владельца не трогает.
ALTER TABLE fin_explain_rules ADD COLUMN IF NOT EXISTS narrowed BOOLEAN NOT NULL DEFAULT true;
ALTER TABLE fin_explain_rules ALTER COLUMN narrowed SET DEFAULT false;
ALTER TABLE fin_explain_rules ADD COLUMN IF NOT EXISTS auto_from TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'UTC');

CREATE TABLE IF NOT EXISTS fin_auto_journal (
    id           BIGSERIAL    PRIMARY KEY,
    tx_id        BIGINT       NOT NULL REFERENCES fin_transactions(id) ON DELETE CASCADE,
    rule         VARCHAR(64)  NOT NULL,             -- owner_rule:<id>
    action       VARCHAR(16)  NOT NULL,             -- applied | undone | revoked | rolled_back (откат 139)
    explanation  TEXT,
    run_id       VARCHAR(36),
    at           TIMESTAMP    NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),
    CONSTRAINT ck_fin_auto_journal_action CHECK (action IN ('applied', 'undone', 'revoked', 'rolled_back'))
);
CREATE INDEX IF NOT EXISTS ix_fin_auto_journal_tx ON fin_auto_journal (tx_id, rule);
CREATE INDEX IF NOT EXISTS ix_fin_auto_journal_at ON fin_auto_journal (at DESC);

COMMIT;
