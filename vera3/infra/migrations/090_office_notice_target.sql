-- 090: журнал доставки отчётов о закрытии хранит, кому и от какого бота ушло сообщение.
-- Нужен для распознавания собственного отправленного сообщения во входящих: совпадение только
-- по аккаунту, чату, боту и номеру сообщения. Старые записи остаются без адреса и не совпадают.
-- Откат: ALTER TABLE office_notice DROP COLUMN account_id, DROP COLUMN chat_id, DROP COLUMN bot_id, DROP COLUMN sent_at.
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE office_notice
    ADD COLUMN IF NOT EXISTS account_id bigint,
    ADD COLUMN IF NOT EXISTS chat_id bigint,
    ADD COLUMN IF NOT EXISTS bot_id bigint,
    ADD COLUMN IF NOT EXISTS sent_at timestamp without time zone;
COMMIT;
