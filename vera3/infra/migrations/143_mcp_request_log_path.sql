-- 143: mcp_request_log.path — журнал пишет все пути сервиса mcp, а не только /mcp.
--
-- Путь известный или обобщённый (vera_mcp/request_log.py::path_label), без строки запроса и номеров.
-- NULL — строка записана до этой миграции: тогда журнал вёл только /mcp.
-- Накат ДО выкладки кода: без колонки строки журнала не пишутся, ответы клиентам не страдают.
-- Откат: infra/migrations/rollback/143_mcp_request_log_path.down.sql.

BEGIN;

SET LOCAL lock_timeout = '5s';

ALTER TABLE mcp_request_log ADD COLUMN IF NOT EXISTS path VARCHAR(64);

INSERT INTO schema_migrations (version, note)
VALUES ('143_mcp_request_log_path', 'mcp_request_log.path: журнал всех путей сервиса mcp')
ON CONFLICT (version) DO NOTHING;

COMMIT;
