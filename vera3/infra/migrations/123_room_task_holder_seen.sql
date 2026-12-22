-- Последнее обращение держателя задачи. Пустое продление аренды двигает эту отметку
-- вместо новой строки heartbeat в room_task_events. Старые строки журнала не меняются.
-- Накатить ДО выкладки кода: ORM читает колонку в каждой выборке room_tasks.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE room_tasks ADD COLUMN IF NOT EXISTS holder_seen_at TIMESTAMP;

COMMIT;
