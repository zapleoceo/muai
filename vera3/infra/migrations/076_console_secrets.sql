-- Пульт (docs/office-panel.md): секреты, введённые владельцем в пульте. Только добавляющая.
-- Значение зашифровано vera_shared.crypto ключом TOKEN_SECRET (в .env сервера, не в БД).
-- Первая строка — 'cloudflare_analytics': токен окна «Сайты».
CREATE TABLE IF NOT EXISTS console_secrets (
    name        VARCHAR(64) PRIMARY KEY,
    value_enc   TEXT        NOT NULL,
    verified_at TIMESTAMP   NOT NULL,
    updated_at  TIMESTAMP   NOT NULL DEFAULT now()
);
