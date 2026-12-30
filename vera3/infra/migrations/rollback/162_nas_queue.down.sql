\set ON_ERROR_STOP on
BEGIN;
LOCK TABLE nas_delivery IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
    IF EXISTS (SELECT FROM nas_delivery) THEN
        RAISE EXCEPTION 'Preserve delivery receipts before removing the queue';
    END IF;
END $$;
DROP TABLE nas_delivery;
DELETE FROM schema_migrations WHERE version = '162_nas_queue';
COMMIT;
