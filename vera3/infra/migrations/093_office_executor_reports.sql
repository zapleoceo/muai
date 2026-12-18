-- 093 (Офис с нуля, A1): паспорт исполнителя v3 и журнал самоотчётов.
--   * office_executors — последний снимок из office_hello v3 / office_report: модель
--     (заявленная), тариф, ярлык аккаунта (email из самоотчёта), железо, окна лимитов.
--   * office_executor_reports — каждый office_report целиком; код держит 14 дней.
-- Только nullable-колонки и новая пустая таблица; старый код их не читает. Идемпотентна.
-- Применять ДО выкладки кода (scripts/apply_migration.sh), после бэкапа.

\set ON_ERROR_STOP on

BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE office_executors ADD COLUMN IF NOT EXISTS plan               VARCHAR(64);
ALTER TABLE office_executors ADD COLUMN IF NOT EXISTS account_label      VARCHAR(128);
ALTER TABLE office_executors ADD COLUMN IF NOT EXISTS account_provider   VARCHAR(32);
ALTER TABLE office_executors ADD COLUMN IF NOT EXISTS model              JSONB;
ALTER TABLE office_executors ADD COLUMN IF NOT EXISTS hardware           JSONB;
ALTER TABLE office_executors ADD COLUMN IF NOT EXISTS limits             JSONB;
ALTER TABLE office_executors ADD COLUMN IF NOT EXISTS limits_source      VARCHAR(16);
ALTER TABLE office_executors ADD COLUMN IF NOT EXISTS limits_measured_at TIMESTAMP;
ALTER TABLE office_executors ADD COLUMN IF NOT EXISTS work               JSONB;

CREATE TABLE IF NOT EXISTS office_executor_reports (
    id          BIGSERIAL   PRIMARY KEY,
    executor_id VARCHAR(64) NOT NULL REFERENCES office_executors (executor_id),
    at          TIMESTAMP   NOT NULL DEFAULT now(),
    body        JSONB       NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS ix_office_executor_reports_exec
    ON office_executor_reports (executor_id, at);

INSERT INTO schema_migrations (version, note)
VALUES ('093_office_executor_reports', 'office_executors passport v3, office_executor_reports')
ON CONFLICT (version) DO NOTHING;
COMMIT;

-- Rollback: ничего не удаляется. Откат = redeploy прежнего кода (колонки и таблица
-- останутся неиспользуемыми). DROP — только решением владельца.
