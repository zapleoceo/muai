-- Пульт (docs/office-panel.md): секреты, введённые владельцем в пульте. Только добавляющая.
-- Значение зашифровано vera_shared.crypto ключом TOKEN_SECRET (в .env сервера, не в БД).
-- Первая строка — 'cloudflare_analytics': токен окна «Сайты».
-- generation растёт при каждом подключении и отключении: запись после внешней проверки
-- проходит только при том же поколении, что было до неё, — устаревшее намерение не побеждает.
-- Отключение оставляет строку с пустым value_enc, чтобы поколение не начиналось заново.
CREATE TABLE IF NOT EXISTS console_secrets (
    name        VARCHAR(64) PRIMARY KEY,
    value_enc   TEXT,
    verified_at TIMESTAMP,
    generation  BIGINT      NOT NULL DEFAULT 0,
    updated_at  TIMESTAMP   NOT NULL DEFAULT now()
);
