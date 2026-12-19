-- 108: журнал прогонов агента «Финансист» (Офис с нуля, T1 §17.3, часть F8).
-- Одна строка — один дневной разбор или ночной пересчёт: когда, чем кончился и короткий итог
-- (сколько привязано, заведено, осталось неизвестных). Из неё карточка Финансиста в «Агентах».
-- Только добавляет новую таблицу; чужие данные не меняются. Идемпотентна.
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

COMMIT;
