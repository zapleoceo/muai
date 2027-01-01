-- Return the account fields saved by 167. A row that has named another account since then, or has moved to a
-- new epoch (another connection), keeps what it has. The schema_migrations record and the copy stay: without
-- the record the next deploy would remove the account again.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
UPDATE office_executors AS e
SET account_provider = b.account_provider, account_label = b.account_label, plan = b.plan,
    limits = b.limits, limits_source = b.limits_source, limits_measured_at = b.limits_measured_at
FROM office_executor_account_backup AS b
WHERE e.executor_id = b.executor_id AND e.epoch = b.epoch AND e.account_label IS NULL;
COMMIT;
