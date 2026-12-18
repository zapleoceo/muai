-- H1 «Вера — единый MCP-хаб» (T1 §18.2 п.2): Duet и DOT — полный доступ ко всем
-- коннекторам хаба, включая будущие (ТЗ владельца #12805, #12807). Входят по OAuth-гранту
-- Веры на ресурс /hub/mcp (мир hub), поэтому их токен хаба — случайный, никому не выданный:
-- войти по нему нельзя, а выпустить свой можно в админке /hub («новый токен»).
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

INSERT INTO hub_agents (name, token_hash, token_prefix, allow, enabled, tools_mode, note) VALUES
 ('claude-duet', encode(sha256(convert_to(gen_random_uuid()::text || clock_timestamp()::text, 'UTF8')), 'hex'),
  'oauth', '["*"]'::jsonb, TRUE, 'full', 'Duet: полный доступ по ТЗ #12805, вход по OAuth Веры'),
 ('dot', encode(sha256(convert_to(gen_random_uuid()::text || clock_timestamp()::text || 'dot', 'UTF8')), 'hex'),
  'oauth', '["*"]'::jsonb, TRUE, 'full', 'DOT: полный доступ по ТЗ #12805, вход по OAuth Веры')
ON CONFLICT (name) DO UPDATE SET allow = '["*"]'::jsonb, enabled = TRUE;

INSERT INTO schema_migrations (version, note)
VALUES ('103_hub_full_agents', 'H1: агенты хаба claude-duet и dot с правом «*»')
ON CONFLICT (version) DO NOTHING;

COMMIT;

-- Rollback: UPDATE hub_agents SET enabled = FALSE WHERE name IN ('claude-duet', 'dot');
