-- 098: денежные факты событий (`event_money`, часть V2 «Офиса с нуля»).
--
-- Одна строка — одна сумма с валютой, найденная в тексте события, во вложении или в
-- распознанном медиа. Через неё `/context/transaction` ищет событие по сумме и дате
-- по индексу, а не регуляркой по `content_text`. Только личные события (пишет
-- `scripts/event_money_backfill.py` по правилу `vera_shared.money.finance_scope`).
--
-- Только добавляет таблицу и индекс; данные других таблиц не меняются. Идемпотентна.
-- Откат: DROP TABLE event_money (производные данные, пересобираются бэкфиллом).
-- Накат: scripts/apply_migration.sh infra/migrations/098_event_money.sql

BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS event_money (
  id          BIGSERIAL PRIMARY KEY,
  event_id    BIGINT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  amount      NUMERIC(20, 2) NOT NULL,
  currency    VARCHAR(8) NOT NULL,
  occurred_at TIMESTAMP NOT NULL,
  origin      VARCHAR(12) NOT NULL DEFAULT 'text',
  excerpt     TEXT NOT NULL DEFAULT '',
  created_at  TIMESTAMP NOT NULL DEFAULT now(),
  CONSTRAINT uq_event_money UNIQUE (event_id, amount, currency, origin),
  CONSTRAINT ck_event_money_origin CHECK (origin IN ('text', 'attachment', 'media'))
);

CREATE INDEX IF NOT EXISTS ix_event_money_amount_time
  ON event_money (amount, occurred_at);

COMMIT;
