-- H1 «Вера — единый MCP-хаб» (T1 §18.2 п.2): Duet и DOT — полный доступ ко всем
-- коннекторам хаба, включая будущие. Решение владельца #13026 (#13142): «2 да полные».
-- Право «*» явно ставится ТОЛЬКО записям claude-duet и dot; других записей миграция не касается.
-- Если такая запись уже была: прежний токен хаба заменяется случайным, никому не выданным
-- (старый vhub_… не получает «*»), enabled и tools_mode не меняются — выключенный владельцем
-- агент остаётся выключенным. Прежнее состояние обеих записей — в hub_agents_pre103 для отката.
-- Вход по OAuth Веры сюда не входит: отдельный PR.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS hub_agents_pre103 (
    name         VARCHAR(32) PRIMARY KEY,
    token_hash   VARCHAR(64) NOT NULL,
    token_prefix VARCHAR(12) NOT NULL,
    allow        JSONB       NOT NULL,
    enabled      BOOLEAN     NOT NULL,
    tools_mode   VARCHAR(8)  NOT NULL,
    note         TEXT        NOT NULL
);

-- Повторный прогон уже применённой миграции ничего не делает: снимок остаётся исходным.
INSERT INTO hub_agents_pre103 (name, token_hash, token_prefix, allow, enabled, tools_mode, note)
SELECT name, token_hash, token_prefix, allow, enabled, tools_mode, note
FROM hub_agents
WHERE name IN ('claude-duet', 'dot')
  AND NOT EXISTS (SELECT 1 FROM schema_migrations WHERE version = '103_hub_full_agents')
ON CONFLICT (name) DO NOTHING;

INSERT INTO hub_agents (name, token_hash, token_prefix, allow, enabled, tools_mode, note)
SELECT v.name, encode(sha256(convert_to(gen_random_uuid()::text || clock_timestamp()::text || v.name, 'UTF8')), 'hex'),
       'oauth', '["*"]'::jsonb, TRUE, 'full', v.note
FROM (VALUES
  ('claude-duet', 'Duet: все коннекторы хаба, включая будущие, решение владельца #13026 (миграция 103)'),
  ('dot', 'DOT: все коннекторы хаба, включая будущие, решение владельца #13026 (миграция 103)')
) AS v(name, note)
WHERE NOT EXISTS (SELECT 1 FROM schema_migrations WHERE version = '103_hub_full_agents')
ON CONFLICT (name) DO UPDATE SET
  allow        = EXCLUDED.allow,
  token_hash   = EXCLUDED.token_hash,
  token_prefix = EXCLUDED.token_prefix,
  note         = EXCLUDED.note;

INSERT INTO schema_migrations (version, note)
VALUES ('103_hub_full_agents', 'H1: claude-duet и dot — право «*» (решение владельца #13026)')
ON CONFLICT (version) DO NOTHING;

COMMIT;

-- Откат возвращает обеим записям точное прежнее состояние из hub_agents_pre103 и удаляет
-- только записи, которых до миграции не было. Остальные записи миграция не меняла.
-- Rollback: BEGIN; UPDATE hub_agents a SET token_hash = p.token_hash, token_prefix = p.token_prefix, allow = p.allow, enabled = p.enabled, tools_mode = p.tools_mode, note = p.note FROM hub_agents_pre103 p WHERE a.name = p.name; DELETE FROM hub_agents WHERE name IN ('claude-duet', 'dot') AND name NOT IN (SELECT name FROM hub_agents_pre103); DROP TABLE hub_agents_pre103; DELETE FROM schema_migrations WHERE version = '103_hub_full_agents'; COMMIT;
