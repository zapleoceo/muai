-- H1 «Вера — единый MCP-хаб» (T1 §18.2 п.2): Duet и DOT — полный доступ ко всем
-- коннекторам хаба, включая будущие (ТЗ владельца #12805, #12807). Входят по OAuth-гранту
-- Веры на ресурс /hub/mcp (мир hub), поэтому их токен хаба — случайный, никому не выданный.
-- Только новые записи: существующую (в том числе выключенную владельцем) миграция не трогает —
-- её права и включение меняет только владелец в админке /hub.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

INSERT INTO hub_agents (name, token_hash, token_prefix, allow, enabled, tools_mode, note) VALUES
 ('claude-duet', encode(sha256(convert_to(gen_random_uuid()::text || clock_timestamp()::text, 'UTF8')), 'hex'),
  'oauth', '["*"]'::jsonb, TRUE, 'full', 'Duet: полный доступ по ТЗ #12805, вход по OAuth Веры (миграция 103)'),
 ('dot', encode(sha256(convert_to(gen_random_uuid()::text || clock_timestamp()::text || 'dot', 'UTF8')), 'hex'),
  'oauth', '["*"]'::jsonb, TRUE, 'full', 'DOT: полный доступ по ТЗ #12805, вход по OAuth Веры (миграция 103)')
ON CONFLICT (name) DO NOTHING;

INSERT INTO schema_migrations (version, note)
VALUES ('103_hub_full_agents', 'H1: агенты хаба claude-duet и dot с правом «*»')
ON CONFLICT (version) DO NOTHING;

COMMIT;

-- Откат удаляет только записи, созданные этой миграцией; бывшие до неё не менялись и остаются как были.
-- Rollback: DELETE FROM hub_agents WHERE name IN ('claude-duet', 'dot') AND token_prefix = 'oauth' AND note LIKE '%(миграция 103)'; DELETE FROM schema_migrations WHERE version = '103_hub_full_agents';
