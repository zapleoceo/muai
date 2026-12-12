-- Пульт (docs/office-panel.md): погашенные одноразовые коды входа. Только добавляющая.
-- Хранится sha256 кода; первичный ключ делает погашение атомарным при любом числе процессов.
CREATE TABLE IF NOT EXISTS console_sso_redemptions (
    code_sha256 VARCHAR(64) PRIMARY KEY,
    redeemed_at TIMESTAMP   NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_console_sso_redemptions_at ON console_sso_redemptions (redeemed_at);
