-- 146: индексы под метки сессий комнаты (Пульт, этап 6, ROOM-07 часть 1).
--
-- session_labels._exclusive_labels зовётся на каждый inbox, в том числе из long-poll для
-- каждого ждущего агента. Раньше она делала три SELECT DISTINCT по всем сообщениям
-- комнаты; теперь берёт метки самого агента и проверяет на занятость только их:
--   * свои метки — room = $1 AND from_agent = $2 AND from_session IS NOT NULL
--     → ix_room_messages_agent_session (index-only по диапазону одного агента);
--   * метка — имя другого агента — room = $1 AND from_agent IN (…)
--     → тот же ix_room_messages_agent_session (полный, не частичный: такое имя могло
--       писать и без сессии);
--   * метка есть у другого агента — room = $1 AND from_session IN (…) AND from_agent <> $2
--     → ix_room_messages_session_agent.
-- Каждая проверка — один запрос на весь список: у одного агента на проде 368 меток.
-- У room_messages был только (room, id): все три чтения шли последовательным проходом.
-- Таблица только растёт. В ORM индексы не описаны: карточка ограничивает правку
-- session_labels.py, миграцией и тестами; тест 146 накатывает этот файл сам.
--
-- CONCURRENTLY: запись в комнату не блокируется, но построение ждёт открытые транзакции,
-- поэтому lock_timeout 5 минут. Вне транзакции, поэтому без BEGIN; прерванный накат оставит
-- INVALID-индекс — apply_migration.sh это ловит и не пишет учёт.
-- Только добавляет; данные не меняются и не удаляются. Идемпотентна (IF NOT EXISTS).
-- Накат: scripts/apply_migration.sh infra/migrations/146_room_messages_label_indexes.sql
-- (до или после выкладки кода — ответ от индексов не зависит, без них только медленнее).
-- Откат: infra/migrations/rollback/146_room_messages_label_indexes.down.sql.

\set ON_ERROR_STOP on
SET lock_timeout = '5min';
SET statement_timeout = 0;

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_room_messages_agent_session
  ON room_messages (room, from_agent, from_session);

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_room_messages_session_agent
  ON room_messages (room, from_session, from_agent)
  WHERE from_session IS NOT NULL;
