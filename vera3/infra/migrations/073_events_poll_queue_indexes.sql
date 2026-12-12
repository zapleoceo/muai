-- 073: частичные индексы под два опроса, которые читали всю таблицу events.
--
-- media-worker (`media_worker/repository.py::_claim_batch`) каждые MEDIA_POLL_S
-- (10 с) ищет `triage_status = 'media_pending'`, а brain-triage
-- (`background_loops.py::_retry_failed_loop`) каждые 120 с ищет
-- `triage_status = 'error'` двумя UPDATE (schedule и release). Индекса ни на
-- одно условие не было (ix_events_retry_due покрывает только `triage_retry_count
-- < 5`, а release его не ставит), поэтому каждый опрос — параллельный seq scan
-- events. Замер на проде 12.12.2026 (580 тыс. строк, ~900 МБ): media 2,4 с и
-- 114 тыс. буферов, error 2,1 с и столько же — при 0 найденных строк.
-- Оба индекса почти пустые (подходящих строк обычно 0), стоят килобайты.
--
-- CONCURRENTLY: без блокировки записи в events. Вне транзакции, поэтому файл без
-- BEGIN; прерванный накат оставит INVALID-индекс — apply_migration.sh это ловит.
-- Только добавляет; данные не меняются. Идемпотентна.

\set ON_ERROR_STOP on
SET lock_timeout = '5s';

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_events_media_pending
  ON events (id DESC)
  WHERE triage_status = 'media_pending';

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_events_triage_error
  ON events (id)
  WHERE triage_status = 'error';
