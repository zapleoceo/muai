-- 089: индексы по времени для сводки пульта (/console/api/overview).
--
-- overview_repo.last_seen и writer_kinds каждые несколько секунд читают события
-- комнаты за 7 дней (`room_task_events.at >= …` без условия на kind), а last_seen
-- ещё и сообщения за 7 дней (`room_messages.created_at >= …`). Подходящего индекса
-- не было: ix_room_task_events_kind_at начинается с kind, у room_messages есть
-- только (room, id). Значит, каждый опрос сводки — три полных прохода по двум самым
-- большим таблицам комнаты, причём room_messages широкая (тела сообщений).
--
-- CONCURRENTLY, как в 073: запись в комнату не блокируется. Вне транзакции, поэтому
-- файл без BEGIN; прерванный накат оставит INVALID-индекс — apply_migration.sh это
-- ловит. Только добавляет; данные не меняются. Идемпотентна.
-- Накат: scripts/apply_migration.sh infra/migrations/089_room_recent_indexes.sql

\set ON_ERROR_STOP on
SET lock_timeout = '5s';

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_room_task_events_at
  ON room_task_events (at);

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_room_messages_created_at
  ON room_messages (created_at);
