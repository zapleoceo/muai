-- 136: карантин битых писем Gmail (ingestor_gmail.gmail_store.quarantine_message). Только добавляет таблицу.
--
-- Письмо, которое приём не смог разобрать или записать, раньше роняло прогон ящика: курсор не двигался,
-- и одно письмо останавливало приём всего ящика. Теперь строка ложится сюда, приём идёт дальше.
-- Ни текста, ни темы, ни адресов: номер письма в Gmail, номер ящика, этап и тип ошибки.
-- Накат: scripts/apply_migration.sh infra/migrations/136_gmail_quarantine.sql (до выкладки кода: без таблицы
-- битое письмо по-старому держит курсор ящика, письма не теряются, но приём ящика стоит).
-- Откат: infra/migrations/rollback/136_gmail_quarantine.down.sql.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS gmail_quarantine (
    id            SERIAL        PRIMARY KEY,
    account_id    INTEGER       NOT NULL,              -- gmail_accounts.id
    message_id    VARCHAR(64)   NOT NULL,              -- id письма в Gmail
    stage         VARCHAR(16)   NOT NULL,              -- parse | insert
    reason        VARCHAR(255)  NOT NULL,              -- тип исключения, без текста письма
    attempts      INTEGER       NOT NULL DEFAULT 1,
    first_seen_at TIMESTAMP     NOT NULL,              -- UTC
    last_seen_at  TIMESTAMP     NOT NULL,              -- UTC
    CONSTRAINT uq_gmail_quarantine_message UNIQUE (account_id, message_id)
);
CREATE INDEX IF NOT EXISTS ix_gmail_quarantine_last_seen ON gmail_quarantine (last_seen_at);

COMMIT;
