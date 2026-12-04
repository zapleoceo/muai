BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE office_notice ADD COLUMN IF NOT EXISTS room_allow_after timestamp without time zone;
COMMIT;
