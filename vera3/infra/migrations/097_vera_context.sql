-- 097: индексы для API контекста Веры (brain-search /context/event, часть V1 «Офиса с нуля»).
--
-- Цепочка письма ищется по metadata->>'thread_id' (его теперь пишет приёмник Gmail
-- и дозаполняет ingestor_gmail.thread_backfill), окно чата WhatsApp — по
-- metadata->>'chat_id'. Без индексов оба запроса шли бы по всем событиям источника.
-- Выражения и литерал source должны совпадать с запросами в
-- vera_shared/events/neighbours.py, иначе планировщик частичный индекс не возьмёт.
--
-- CONCURRENTLY, как в 073 и 089: запись событий не блокируется. Вне транзакции,
-- поэтому файл без BEGIN. Только добавляет; данные не меняются. Идемпотентна.
-- Накат: scripts/apply_migration.sh infra/migrations/097_vera_context.sql

\set ON_ERROR_STOP on
SET lock_timeout = '5s';

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_events_gmail_thread_time
  ON events ((metadata->>'thread_id'), occurred_at DESC)
  WHERE source = 'gmail';

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_events_wa_chat_time
  ON events ((metadata->>'chat_id'), occurred_at DESC)
  WHERE source = 'whatsapp';
