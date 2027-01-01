-- Owner task muai-remove-claude-itstep-from-server-20270101: the Claude IT STEP subscription leaves the
-- agent registry and the «Агенты» screen. Registrations, reports and events stay; only the account fields
-- of those rows are cleared, after they are copied to office_executor_account_backup.
-- Rollback: infra/migrations/rollback/167_remove_itstep_claude_accounts.down.sql.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
CREATE TABLE IF NOT EXISTS office_executor_account_backup (
    executor_id        varchar(64) PRIMARY KEY,
    epoch              bigint NOT NULL,
    account_provider   varchar(32),
    account_label      varchar(128),
    plan               varchar(64),
    limits             jsonb,
    limits_source      varchar(16),
    limits_measured_at timestamp,
    saved_at           timestamptz NOT NULL DEFAULT now()
);
INSERT INTO office_executor_account_backup
    (executor_id, epoch, account_provider, account_label, plan, limits, limits_source, limits_measured_at)
SELECT executor_id, epoch, account_provider, account_label, plan, limits::jsonb, limits_source, limits_measured_at
FROM office_executors
WHERE lower(account_provider) IN ('anthropic', 'claude') AND lower(account_label) LIKE '%@itstep.org'
ON CONFLICT (executor_id) DO NOTHING;
UPDATE office_executors AS e
SET account_provider = NULL, account_label = NULL, plan = NULL,
    limits = NULL, limits_source = NULL, limits_measured_at = NULL
FROM office_executor_account_backup AS b
WHERE e.executor_id = b.executor_id
  AND lower(e.account_provider) IN ('anthropic', 'claude') AND lower(e.account_label) LIKE '%@itstep.org';
INSERT INTO schema_migrations (version, note)
VALUES ('167_remove_itstep_claude_accounts', 'Remove the Claude IT STEP account from the agent registry')
ON CONFLICT (version) DO NOTHING;
COMMIT;
