-- Optional annotations on the existing Vera usage mirror. Old clients keep writing NULL.
BEGIN;
SET LOCAL lock_timeout = '4s';
ALTER TABLE usage_log ADD COLUMN IF NOT EXISTS meter jsonb;
ALTER TABLE usage_log ADD COLUMN IF NOT EXISTS receipt_key varchar(80);
COMMIT;

CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS ux_usage_receipt
    ON usage_log (receipt_key) WHERE receipt_key IS NOT NULL;
