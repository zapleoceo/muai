-- H1 Telegram в хабе: «поколение доступа» коннектора personal/telegram.
-- Отправка, подготовленная при одном поколении, не оживает после выключения и повторного
-- включения строки (или смены её адреса): при согласовании и перед отправкой поколение сверяется
-- с текущим (vera_shared/hub/telegram.py). Поколение есть у строки коннектора (enabled, url,
-- transport) и у агента хаба (enabled, allow): повторная выдача прав не оживляет старые отправки.
-- Счётчик общий (sequence), поэтому не повторяется даже если строку удалить и создать заново.
-- Только добавляющая и идемпотентная; существующих данных не меняет.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE SEQUENCE IF NOT EXISTS hub_access_generation_seq;

ALTER TABLE hub_upstreams
    ADD COLUMN IF NOT EXISTS access_generation BIGINT NOT NULL DEFAULT nextval('hub_access_generation_seq');

CREATE OR REPLACE FUNCTION hub_bump_access_generation() RETURNS trigger AS $$
BEGIN
    NEW.access_generation := nextval('hub_access_generation_seq');
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS hub_upstreams_access_generation ON hub_upstreams;
CREATE TRIGGER hub_upstreams_access_generation
    BEFORE UPDATE ON hub_upstreams
    FOR EACH ROW
    WHEN (OLD.enabled IS DISTINCT FROM NEW.enabled OR OLD.url IS DISTINCT FROM NEW.url
          OR OLD.transport IS DISTINCT FROM NEW.transport)
    EXECUTE FUNCTION hub_bump_access_generation();

ALTER TABLE hub_agents
    ADD COLUMN IF NOT EXISTS access_generation BIGINT NOT NULL DEFAULT nextval('hub_access_generation_seq');

DROP TRIGGER IF EXISTS hub_agents_access_generation ON hub_agents;
CREATE TRIGGER hub_agents_access_generation
    BEFORE UPDATE ON hub_agents
    FOR EACH ROW
    WHEN (OLD.enabled IS DISTINCT FROM NEW.enabled OR OLD.allow::text IS DISTINCT FROM NEW.allow::text)
    EXECUTE FUNCTION hub_bump_access_generation();

INSERT INTO schema_migrations (version, note)
VALUES ('109_hub_access_generation', 'H1: поколение доступа коннектора хаба (отзыв подготовленных отправок)')
ON CONFLICT (version) DO NOTHING;

COMMIT;

-- Rollback: UPDATE telegram_duet_pending SET status = 'revoked', text = NULL WHERE grant_family LIKE 'hub:%' AND status IN ('pending', 'approved'); DROP TRIGGER hub_agents_access_generation ON hub_agents; DROP TRIGGER hub_upstreams_access_generation ON hub_upstreams; DROP FUNCTION hub_bump_access_generation(); ALTER TABLE hub_agents DROP COLUMN access_generation; ALTER TABLE hub_upstreams DROP COLUMN access_generation; DELETE FROM schema_migrations WHERE version = '109_hub_access_generation';
-- Последовательность hub_access_generation_seq при откате НЕ удаляется: повторный накат продолжает счёт и не выдаёт старых поколений.
