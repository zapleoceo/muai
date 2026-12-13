-- 080: отправки Claude Duet в Telegram, ждущие кнопки владельца в боте Веры.
--
-- Агент только готовит отправку (telegram_send_prepare). Бот показывает Диме превью
-- с кнопками «Отправить» / «Отмена», и отправку выполняет сервер по нажатию владельца.
-- Текст лежит здесь только до решения или до истечения TTL (10 мин): любое конечное
-- состояние обнуляет его. В журнал mcp_audit текст не пишется.
-- Новая пустая таблица; прочее не меняется. Идемпотентна. Применять ДО выкладки кода.

\set ON_ERROR_STOP on

BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS telegram_duet_pending (
    id                 VARCHAR(32)  PRIMARY KEY,
    client_id          VARCHAR(512) NOT NULL,
    chat_id            BIGINT       NOT NULL,
    chat_title         VARCHAR(256) NOT NULL DEFAULT '',
    reply_to           INTEGER,
    text               TEXT,
    payload_hash       VARCHAR(64)  NOT NULL,
    status             VARCHAR(16)  NOT NULL DEFAULT 'pending',
    created_at         TIMESTAMP    NOT NULL,
    expires_at         TIMESTAMP    NOT NULL,
    notice_message_id  BIGINT,
    decided_at         TIMESTAMP,
    message_id         BIGINT
);

CREATE INDEX IF NOT EXISTS ix_telegram_duet_pending_status
    ON telegram_duet_pending (status, expires_at);

COMMIT;
