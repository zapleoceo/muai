-- 106: объяснения операций Финансов (Офис с нуля, T1 §8.4, часть F5, шаг 2). Только добавляет, идемпотентна.
-- Отдельные таблицы: fin_transactions не трогаем (колонки status/explanation там остаются пустыми).
-- Накат: scripts/apply_migration.sh infra/migrations/106_fin_explanations.sql (после проверенной копии базы).
-- Откат: infra/migrations/rollback/106_fin_explanations.down.sql (таблицы новые, потерь чужих данных нет).

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS fin_explanations (
    tx_id         BIGINT PRIMARY KEY REFERENCES fin_transactions(id) ON DELETE CASCADE,
    status        VARCHAR(16)  NOT NULL,            -- explained | unknown | needs_owner
    explanation   TEXT,
    explained_by  VARCHAR(16)  NOT NULL,            -- rule | agent | vera | owner
    rule          VARCHAR(64),                      -- own_transfer | owner_rule:<id> | …
    confidence    REAL,
    linked_tx_id  BIGINT,                           -- вторая половина перевода между своими счетами
    run_id        VARCHAR(36),                      -- проход, создавший строку: откат берёт только его строки
    edited_by_owner BOOLEAN    NOT NULL DEFAULT false,  -- владелец правил руками: откат прохода такую строку не трогает
    explained_at  TIMESTAMP    NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),
    CONSTRAINT ck_fin_explanations_status CHECK (status IN ('explained', 'unknown', 'needs_owner'))
);
CREATE INDEX IF NOT EXISTS ix_fin_explanations_status ON fin_explanations (status, explained_at DESC);
CREATE INDEX IF NOT EXISTS ix_fin_explanations_run ON fin_explanations (run_id) WHERE run_id IS NOT NULL;

-- Ответ владельца на разбор «неизвестной» становится правилом для похожих операций.
CREATE TABLE IF NOT EXISTS fin_explain_rules (
    id          BIGSERIAL PRIMARY KEY,
    pattern     VARCHAR(160) NOT NULL,
    explanation TEXT         NOT NULL,
    direction   VARCHAR(3),                         -- in | out | NULL
    currency    VARCHAR(16),
    archived    BOOLEAN      NOT NULL DEFAULT false,
    created_at  TIMESTAMP    NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),
    CONSTRAINT ck_fin_explain_rules_direction CHECK (direction IS NULL OR direction IN ('in', 'out')),
    CONSTRAINT ck_fin_explain_rules_pattern CHECK (btrim(pattern) <> '')
);

COMMIT;
