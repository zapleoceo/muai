-- Облачные сессии Codex: агент хаба codex-cloud с общей ролью @developer, как у claude-cloud.
-- Решение владельца 02.01.2027. Входит он по OAuth (HUB_OAUTH_ACTORS): токен случайный и никому не выдан.
-- Уже заведённую запись миграция не меняет: выключенный владельцем агент остаётся выключенным.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

INSERT INTO hub_agents (name, token_hash, token_prefix, allow, enabled, tools_mode, note)
SELECT 'codex-cloud', encode(sha256(convert_to(gen_random_uuid()::text || gen_random_uuid()::text, 'UTF8')), 'hex'),
       'oauth', '["@developer"]'::jsonb, TRUE, 'full', 'Codex Cloud: роль разработчика, решение владельца 02.01.2027 (миграция 169)'
WHERE NOT EXISTS (SELECT 1 FROM schema_migrations WHERE version = '169_hub_codex_cloud')
ON CONFLICT (name) DO NOTHING;

INSERT INTO schema_migrations (version, note)
VALUES ('169_hub_codex_cloud', 'codex-cloud: агент хаба с ролью @developer')
ON CONFLICT (version) DO NOTHING;

COMMIT;
