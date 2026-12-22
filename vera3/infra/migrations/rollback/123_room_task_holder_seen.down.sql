-- Откат 123. Сначала вернуть прежнюю версию кода: новая читает эту колонку.
-- Теряются только отметки продлений аренды, журнал room_task_events не затронут.
-- Запуск: docker exec -i vera3-postgres psql -U vera -d vera < infra/migrations/rollback/123_room_task_holder_seen.down.sql
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE room_tasks DROP COLUMN IF EXISTS holder_seen_at;

DO $$
BEGIN
    IF to_regclass('public.schema_migrations') IS NOT NULL THEN
        DELETE FROM schema_migrations WHERE version = '123_room_task_holder_seen';
    END IF;
END $$;

COMMIT;
