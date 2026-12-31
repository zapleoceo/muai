-- Откат 165. Сначала вернуть прежний код: новый читает и пишет эти колонки. Связи и отдельное ТЗ пропадут.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE room_tasks DROP COLUMN IF EXISTS links;
ALTER TABLE room_tasks DROP COLUMN IF EXISTS brief;
DELETE FROM schema_migrations WHERE version = '165_room_task_brief_links';
COMMIT;
