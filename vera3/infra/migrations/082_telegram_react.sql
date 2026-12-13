-- 082: правила реакции Веры на новые входящие Telegram (autoreact).
--
-- Владелец задаёт правила словами через Claude Duet (scope telegram:rules). Без правила
-- реакции нет. llm_notice_due — бот должен сообщить владельцу, что правило теперь отдаёт
-- тексты чатов модели (включён allow_llm или изменены фильтры такого правила).
-- telegram_react_log — журнал решений без текстов (одна строка на событие:
-- уникальный event_id защищает от повтора). telegram_react_cursor — одна строка, до
-- какого события цикл дошёл; при первом включении цикл ставит её на max(events.id), так
-- что история не обрабатывается. Роли vera_ro таблицы не выданы и явно отозваны.
-- Новые пустые таблицы; прочее не меняется. Идемпотентна. Применять ДО выкладки кода.

\set ON_ERROR_STOP on

BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS telegram_react_rules (
    id              SERIAL       PRIMARY KEY,
    name            VARCHAR(80)  NOT NULL,
    enabled         BOOLEAN      NOT NULL DEFAULT TRUE,
    priority        INTEGER      NOT NULL DEFAULT 100,
    chat_ids        JSONB,
    sender_ids      JSONB,
    chat_kinds      JSONB,
    keywords        JSONB,
    weekdays        JSONB,
    hour_from       SMALLINT,
    hour_to         SMALLINT,
    tz              VARCHAR(64)  NOT NULL DEFAULT 'Asia/Ho_Chi_Minh',
    action          VARCHAR(16)  NOT NULL,
    digest_minutes  INTEGER,
    instructions    TEXT,
    allow_llm       BOOLEAN      NOT NULL DEFAULT FALSE,
    llm_notice_due  BOOLEAN      NOT NULL DEFAULT FALSE,
    created_at      TIMESTAMP    NOT NULL,
    updated_at      TIMESTAMP    NOT NULL,
    CONSTRAINT ck_telegram_react_rules_action
        CHECK (action IN ('none', 'notify', 'digest', 'draft'))
);

CREATE TABLE IF NOT EXISTS telegram_react_log (
    id          BIGSERIAL    PRIMARY KEY,
    event_id    BIGINT       NOT NULL,
    rule_id     INTEGER,
    action      VARCHAR(16)  NOT NULL,
    outcome     VARCHAR(32)  NOT NULL,
    created_at  TIMESTAMP    NOT NULL,
    message_key VARCHAR(48)
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_telegram_react_log_event
    ON telegram_react_log (event_id);
-- Одно сообщение бывает двумя событиями (tg:11:7 и tg:-11:7): ключ «маркированный чат:msg_id»
-- пропускает к действию только первое. NULL (нет msg_id) уникальность не ограничивает.
CREATE UNIQUE INDEX IF NOT EXISTS ux_telegram_react_log_message
    ON telegram_react_log (message_key);
CREATE INDEX IF NOT EXISTS ix_telegram_react_log_action
    ON telegram_react_log (action, created_at);

CREATE TABLE IF NOT EXISTS telegram_react_cursor (
    id             SMALLINT   PRIMARY KEY CHECK (id = 1),
    last_event_id  BIGINT     NOT NULL,
    updated_at     TIMESTAMP  NOT NULL
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'vera_ro') THEN
        REVOKE ALL ON telegram_react_rules, telegram_react_log, telegram_react_cursor
            FROM vera_ro;
        REVOKE ALL ON SEQUENCE telegram_react_rules_id_seq, telegram_react_log_id_seq
            FROM vera_ro;
    END IF;
END
$$;

COMMIT;
