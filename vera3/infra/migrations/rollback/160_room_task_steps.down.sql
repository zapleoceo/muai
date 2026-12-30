-- Откат 160. Сначала вернуть прежний код: новый читает и пишет колонку steps. Записанные шаги пропадут.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE room_tasks DROP COLUMN IF EXISTS steps;
DELETE FROM schema_migrations WHERE version = '160_room_task_steps';
COMMIT;
