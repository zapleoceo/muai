-- 108: таблицы агента «Финансист» (Офис с нуля, T1 §17.3, часть F8). Только добавляет новые таблицы;
-- чужие данные не меняются. Идемпотентна.
--   financier_runs        — журнал прогонов: дневной разбор и ночной пересчёт, итог для карточки в «Агентах».
--   financier_suggestions — предложения владельцу (платёж плана, чек, объяснение, обязательство, вопрос).
--                           Денежных фактов Финансист сам не пишет. (kind, key) уникальны навсегда:
--                           отклонённое владельцем не создаётся снова. Частичные индексы: одна операция —
--                           не больше одного платежа плана, платёж — одной операции, чек — одной операции.
--   financier_seen        — что уже разобрано и с каким входом: модель не зовётся повторно без нового
--                           входа; счётчик попыток не даёт одной сбойной операции держать курсор.
-- Накат: scripts/apply_migration.sh infra/migrations/108_financier_runs.sql
-- Откат: infra/migrations/rollback/108_financier_runs.down.sql (без потери строк).
-- deferred-until: 2026-12-31

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS financier_runs (
    id           BIGSERIAL PRIMARY KEY,
    kind         VARCHAR(16) NOT NULL,                  -- daily | nightly
    started_at   TIMESTAMP   NOT NULL,
    finished_at  TIMESTAMP   NOT NULL,
    status       VARCHAR(16) NOT NULL,                  -- ok | partial | error
    summary      JSONB       NOT NULL DEFAULT '{}'::jsonb,
    model        VARCHAR(120),
    error_kind   VARCHAR(64),
    CONSTRAINT ck_financier_runs_kind CHECK (kind IN ('daily', 'nightly')),
    CONSTRAINT ck_financier_runs_status CHECK (status IN ('ok', 'partial', 'error'))
);
CREATE INDEX IF NOT EXISTS ix_financier_runs_kind_time ON financier_runs (kind, finished_at DESC);

CREATE TABLE IF NOT EXISTS financier_suggestions (
    id          BIGSERIAL PRIMARY KEY,
    kind        VARCHAR(16)  NOT NULL,                  -- plan_paid | event_link | explanation | obligation | question
    key         VARCHAR(200) NOT NULL,
    tx_id       BIGINT,
    target_id   BIGINT,                                 -- платёж плана или событие-чек
    payload     JSONB        NOT NULL DEFAULT '{}'::jsonb,
    confidence  REAL,
    status      VARCHAR(12)  NOT NULL DEFAULT 'open',   -- open | accepted | rejected
    created_at  TIMESTAMP    NOT NULL,
    decided_at  TIMESTAMP,
    decided_by  VARCHAR(64),
    CONSTRAINT ck_financier_suggestions_kind
        CHECK (kind IN ('plan_paid', 'event_link', 'explanation', 'obligation', 'question')),
    CONSTRAINT ck_financier_suggestions_status CHECK (status IN ('open', 'accepted', 'rejected'))
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_financier_suggestions_key ON financier_suggestions (kind, key);
CREATE UNIQUE INDEX IF NOT EXISTS ux_financier_suggestions_plan_tx ON financier_suggestions (tx_id)
    WHERE kind = 'plan_paid' AND status <> 'rejected';
CREATE UNIQUE INDEX IF NOT EXISTS ux_financier_suggestions_plan_item ON financier_suggestions (target_id)
    WHERE kind = 'plan_paid' AND status <> 'rejected';
CREATE UNIQUE INDEX IF NOT EXISTS ux_financier_suggestions_receipt ON financier_suggestions (target_id)
    WHERE kind = 'event_link' AND status <> 'rejected';

CREATE TABLE IF NOT EXISTS financier_seen (
    subject      VARCHAR(64) PRIMARY KEY,               -- tx:<id> | inbox:<id>
    fingerprint  VARCHAR(64) NOT NULL,
    attempts     INTEGER     NOT NULL DEFAULT 0,
    outcome      VARCHAR(16) NOT NULL,                  -- done | error
    updated_at   TIMESTAMP   NOT NULL
);

COMMIT;
