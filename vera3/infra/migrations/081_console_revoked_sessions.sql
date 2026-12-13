-- Пульт (docs/office-panel.md): отозванные входы. Только добавляющая.
-- Выход пишет sid своего входа; кука с этим sid больше не принимается ни API, ни потоком.
-- Строки старше полного срока сессии (7 дней) удаляются при следующем выходе.
CREATE TABLE IF NOT EXISTS console_revoked_sessions (
    sid        VARCHAR(32) PRIMARY KEY,
    revoked_at TIMESTAMP   NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_console_revoked_sessions_at ON console_revoked_sessions (revoked_at);
