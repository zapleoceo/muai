-- 128: правило владельца из его ответа (Финансист, F8). Только добавляет колонки и индексы, идемпотентна.
--
-- Ответ владельца по одной операции становится правилом для таких же операций: тот же получатель целиком,
-- тот же подтверждённый счёт, направление и валюта. Правило помнит, из какого ответа оно взято (source_ref),
-- его дату (answered_at) и номер версии для этого получателя (version). Отзыв владельца — revoked_at.
-- Прежние правила по подстроке (source_ref IS NULL) не меняются.
-- Накат: scripts/apply_migration.sh infra/migrations/128_fin_explain_rule_source.sql (после 106).
-- Откат: infra/migrations/rollback/128_fin_explain_rule_source.down.sql (сначала вернуть прежний код).

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE fin_explain_rules
    ADD COLUMN IF NOT EXISTS exact         BOOLEAN     NOT NULL DEFAULT false,  -- pattern — получатель целиком
    ADD COLUMN IF NOT EXISTS account_id    BIGINT,                              -- только операции этого счёта
    ADD COLUMN IF NOT EXISTS rule_key      VARCHAR(32),                         -- получатель, счёт, направление, валюта
    ADD COLUMN IF NOT EXISTS version       INTEGER     NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS source_ref    VARCHAR(80),                         -- ответ владельца: tx:<id>@<время> | edit:<id>@<время>
    ADD COLUMN IF NOT EXISTS answered_at   TIMESTAMP,
    ADD COLUMN IF NOT EXISTS superseded_by BIGINT,                              -- более поздний ответ с другим текстом
    ADD COLUMN IF NOT EXISTS revoked_at    TIMESTAMP;

-- Один ответ — одно правило; на одного получателя одного счёта — одно действующее правило и сквозные версии.
CREATE UNIQUE INDEX IF NOT EXISTS ux_fin_explain_rules_source ON fin_explain_rules (source_ref)
    WHERE source_ref IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ux_fin_explain_rules_live ON fin_explain_rules (rule_key)
    WHERE rule_key IS NOT NULL AND NOT archived;
CREATE UNIQUE INDEX IF NOT EXISTS ux_fin_explain_rules_version ON fin_explain_rules (rule_key, version)
    WHERE rule_key IS NOT NULL;

COMMIT;
