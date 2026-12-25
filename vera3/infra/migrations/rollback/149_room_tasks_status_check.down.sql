-- Откат 149. Код от ограничения не зависит, порядок любой.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE room_tasks DROP CONSTRAINT IF EXISTS ck_room_tasks_status;
DELETE FROM schema_migrations WHERE version = '149_room_tasks_status_check';
COMMIT;
