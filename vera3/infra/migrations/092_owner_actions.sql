-- 092: журнал действий владельца (Офис с нуля, T1 §4.1, часть D2).
--
-- Сюда пишут Дуэт, Dot и сам пульт, когда владелец что-то сделал в чужой
-- системе (сменил настройки API, вошёл с нового устройства…). Уведомление
-- безопасности, которое пришло после такой записи, закрывается как ожидаемое;
-- без записи — сразу показывается владельцу (vera_shared.inbox.owner_actions).
-- Совпадение только точное: система + аккаунт + действие + параметры, окно 30 мин.
--
-- Только добавляет; данные не меняются. Идемпотентна.
-- Накат: scripts/apply_migration.sh infra/migrations/092_owner_actions.sql

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS owner_actions (
    id          BIGSERIAL PRIMARY KEY,
    at          TIMESTAMP    NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),  -- когда владелец это сделал, UTC
    system      VARCHAR(64)  NOT NULL,           -- bybit, github, google …
    account     VARCHAR(255) NOT NULL,
    action      VARCHAR(64)  NOT NULL,           -- api_settings_changed, login_new_device …
    params      JSONB        NOT NULL DEFAULT '{}'::jsonb,
    source      VARCHAR(32)  NOT NULL,           -- duet | dot | console | owner_retro
    recorded_by VARCHAR(128),
    confirmed   BOOLEAN      NOT NULL DEFAULT TRUE
);

CREATE INDEX IF NOT EXISTS ix_owner_actions_match ON owner_actions (system, account, action, at DESC);

COMMIT;
