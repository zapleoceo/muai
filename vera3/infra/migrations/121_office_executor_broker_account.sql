-- 121: имя учётки AIbroker у серверного исполнителя (account_id из capacity брокера,
--   например owner, claude-2). Отдельно от account_label: тот принимает только email.
-- Только nullable-колонка; старый код её не читает. Идемпотентна.
-- Применять ДО выкладки кода (scripts/apply_migration.sh), после бэкапа: новый код читает колонку.

\set ON_ERROR_STOP on

BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE office_executors ADD COLUMN IF NOT EXISTS broker_account VARCHAR(64);

INSERT INTO schema_migrations (version, note)
VALUES ('121_office_executor_broker_account', 'office_executors.broker_account')
ON CONFLICT (version) DO NOTHING;
COMMIT;

-- Rollback: ничего не удаляется. Откат = redeploy прежнего кода (колонка останется
-- неиспользуемой). DROP — только решением владельца.
