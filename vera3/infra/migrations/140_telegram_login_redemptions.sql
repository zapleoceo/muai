-- 140: использованные подписи входа через Telegram (console/sso_repo.py). Только добавляет таблицу.
--
-- Хранится sha256 подписи; первичный ключ пропускает её один раз при любом числе процессов.
-- Записи старше суток удаляет сам вход. Выданные сессии не затрагиваются.
-- Накат: scripts/apply_migration.sh infra/migrations/140_telegram_login_redemptions.sql ДО выкладки кода:
-- без таблицы новый вход отвечает 503 (уже открытые сессии работают).
-- Откат: сначала вернуть код, затем infra/migrations/rollback/140_telegram_login_redemptions.down.sql.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS telegram_login_redemptions (
    signature_sha256 VARCHAR(64) PRIMARY KEY,
    redeemed_at      TIMESTAMP   NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_telegram_login_redemptions_at ON telegram_login_redemptions (redeemed_at);

COMMIT;
