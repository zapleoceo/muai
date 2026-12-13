-- 080: отправки Claude Duet в Telegram, ждущие кнопки владельца в боте Веры.
--
-- Агент только готовит отправку (telegram_send_prepare). Бот показывает Диме превью
-- с кнопками «Отправить» / «Отмена», и отправку выполняет сервер по нажатию владельца.
-- Текст лежит здесь только до решения или до истечения TTL (10 мин): любое конечное
-- состояние и фоновая зачистка бота обнуляют его. Он зашифрован ключом от
-- DUET_APPROVAL_SECRET (есть только у bot-telegram и ingestor-telegram), а роли vera_ro
-- таблица не выдана и явно отозвана. В журнал mcp_audit текст не пишется.
-- grant_family — семейство OAuth-гранта: отзыв удаляет семейство и гасит отправку.
-- Новая пустая таблица; прочее не меняется. Идемпотентна. Применять ДО выкладки кода.

\set ON_ERROR_STOP on

BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS telegram_duet_pending (
    id                 VARCHAR(32)  PRIMARY KEY,
    client_id          VARCHAR(512) NOT NULL,
    grant_family       VARCHAR(64)  NOT NULL,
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

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'vera_ro') THEN
        REVOKE ALL ON telegram_duet_pending FROM vera_ro;
    END IF;
END
$$;

COMMIT;
