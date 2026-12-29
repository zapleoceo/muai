\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

DROP TRIGGER IF EXISTS office_dependency_done ON room_tasks;
DROP FUNCTION IF EXISTS office_dependency_done_notify();
DELETE FROM schema_migrations WHERE version = '156_office_dependency_done';

COMMIT;
