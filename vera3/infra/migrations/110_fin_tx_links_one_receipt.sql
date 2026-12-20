-- 110: один чек — одна операция (D3, ответ на ревью DOT #13611).
--
-- Частичный уникальный индекс по событию: у чека (event_id) может быть не больше одной связи
-- `kind = 'receipt'` — автоматической (`d3:auto`) или подтверждённой владельцем. Параллельные
-- прогоны и ручное подтверждение, гоняющиеся за один чек, упираются в индекс в базе, а не в
-- проверку на стороне кода. Предложения (`receipt_candidate`) индексом не ограничены.
--
-- Только добавляет индекс; данные не меняются. Идемпотентна. Если в fin_tx_links уже есть два
-- `receipt` на одно событие — накат остановится (на проде 20.12 строк в таблице 0).
-- Откат (не трогает данные): infra/migrations/rollback/110_fin_tx_links_one_receipt.down.sql
-- Накат: scripts/apply_migration.sh infra/migrations/110_fin_tx_links_one_receipt.sql

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE UNIQUE INDEX IF NOT EXISTS ux_fin_tx_links_one_receipt
  ON fin_tx_links (event_id) WHERE kind = 'receipt';

COMMIT;
