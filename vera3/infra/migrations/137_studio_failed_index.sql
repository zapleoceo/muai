-- 137: индекс прекращённых заданий входящих (state = failed).
--
-- Сигнал о застрявших (console/inbox/failed.py::find_failed) раз в две минуты искал задания, у которых
-- кончились попытки, и для этого читал все inbox_job и inbox_delivery. Таких заданий единицы, поэтому
-- индекс частичный.
--
-- CONCURRENTLY: запись в console_studio_items не блокируется. Вне транзакции, поэтому без BEGIN;
-- прерванный накат оставит INVALID-индекс, apply_migration.sh это ловит и не пишет учёт.
-- Только добавляет; данные не меняются. Идемпотентна (IF NOT EXISTS).
-- Накат: scripts/apply_migration.sh infra/migrations/137_studio_failed_index.sql (до или после
-- выкладки кода: код от индекса не зависит).
-- Откат: infra/migrations/rollback/137_studio_failed_index.down.sql.

\set ON_ERROR_STOP on
SET lock_timeout = '5s';
SET statement_timeout = 0;

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_studio_failed
  ON console_studio_items (kind, (body->>'failed_at'))
  WHERE body->>'state' = 'failed';
