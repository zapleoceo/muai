-- Stop writers using the new columns before downgrading the schema.
DROP INDEX CONCURRENTLY IF EXISTS ux_usage_receipt;
BEGIN;
SET LOCAL lock_timeout = '4s';
ALTER TABLE usage_log DROP COLUMN IF EXISTS meter, DROP COLUMN IF EXISTS receipt_key;
COMMIT;
