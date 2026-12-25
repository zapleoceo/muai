-- 134: индексы room_tasks под реальные запросы Пульта и сторожа (рефакторинг Пульта, этап 0).
--
-- У room_tasks был только первичный ключ (room, task_id), поэтому каждый запрос ниже
-- читал всю таблицу:
--   * открытые карточки комнаты по статусу — room/task_queue.py (list_tasks, очередь
--     open), console/agents_screen.py, stall.py → ix_room_tasks_room_status
--     (частичный: done/cancelled — большая часть строк, их не ищут);
--   * держатель аренды — console/repo.py::live_leases, room/watchdog.py, task_queue.py
--     (мои карточки) → ix_room_tasks_holder. Без lease_until: его меняет каждое продление
--     аренды, с ним обновление перестало бы быть HOT (на проде 25.12 HOT — 90%);
--   * проект — task_queue.py (очередь по проекту), inbox/rules_editor.py, queue_view.py
--     → ix_room_tasks_project;
--   * waiting_until — task_queue.py (отложенные до срока) → ix_room_tasks_waiting_until.
-- Те же индексы описаны в ORM (vera_shared/db/models_room.py::RoomTaskRow).
--
-- CONCURRENTLY: запись в room_tasks не блокируется. Вне транзакции, поэтому без BEGIN;
-- прерванный накат оставит INVALID-индекс — apply_migration.sh это ловит и не пишет учёт.
-- Только добавляет; данные не меняются. Идемпотентна (IF NOT EXISTS).
-- Накат: scripts/apply_migration.sh infra/migrations/134_room_tasks_indexes.sql (до или после
-- выкладки кода — код от индексов не зависит).
-- Откат: infra/migrations/rollback/134_room_tasks_indexes.down.sql.

\set ON_ERROR_STOP on
SET lock_timeout = '5s';
SET statement_timeout = 0;

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_room_tasks_room_status
  ON room_tasks (room, status)
  WHERE status NOT IN ('done', 'cancelled');

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_room_tasks_holder
  ON room_tasks (lease_holder)
  WHERE lease_holder IS NOT NULL;

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_room_tasks_project
  ON room_tasks (room, project)
  WHERE project IS NOT NULL;

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_room_tasks_waiting_until
  ON room_tasks (waiting_until)
  WHERE waiting_until IS NOT NULL;
