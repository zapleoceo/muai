-- 088: сбор локаций с устройств владельца (OwnTracks, Vera Listener, трекер скутера).
-- Только добавляет две таблицы. Откат: DROP TABLE device_locations, device_tokens.
-- Сбор по устройству выключен, пока владелец не включит (enabled = false по умолчанию).
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS device_tokens (
    device_id VARCHAR(64) PRIMARY KEY,
    kind VARCHAR(16) NOT NULL,                 -- owntracks | listener | tracker
    label VARCHAR(120),
    token_sha256 VARCHAR(64) NOT NULL,         -- хэш; сам токен показывается один раз
    enabled BOOLEAN NOT NULL DEFAULT false,
    retention_days INTEGER NOT NULL DEFAULT 90,
    revoked_at TIMESTAMP WITHOUT TIME ZONE,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS device_locations (
    device_id VARCHAR(64) NOT NULL REFERENCES device_tokens (device_id) ON DELETE CASCADE,
    ts TIMESTAMP WITHOUT TIME ZONE NOT NULL,   -- время точки (UTC)
    lat DOUBLE PRECISION NOT NULL,
    lon DOUBLE PRECISION NOT NULL,
    acc_m DOUBLE PRECISION,
    received_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now(),
    PRIMARY KEY (device_id, ts)                -- повтор точки не удваивает историю
);
CREATE INDEX IF NOT EXISTS ix_device_locations_ts ON device_locations (ts);

COMMIT;
