-- 146: закрытые входы Пульта и дашборда (dashboard/closed_sessions.py). Только добавляет таблицу.
--
-- Строка на закрытый вход: sha256 его номера. Строка 'all' хранит время последнего «Выйти везде»:
-- входы не новее него не принимаются. Записи старше 31 дня удаляет сам выход.
-- Накат: scripts/apply_migration.sh infra/migrations/146_closed_sessions.sql ДО выкладки кода:
-- без таблицы вход не проверить, страницы отвечают 503.
-- Откат: сначала вернуть код, затем infra/migrations/rollback/146_closed_sessions.down.sql.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS closed_sessions (
    session_sha256 VARCHAR(64) PRIMARY KEY,
    closed_at      TIMESTAMP   NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_closed_sessions_at ON closed_sessions (closed_at);

COMMIT;
