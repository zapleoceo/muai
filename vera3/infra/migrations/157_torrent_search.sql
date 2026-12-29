\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
INSERT INTO hub_upstreams
    (project, slug, title, transport, url, auth_kind, enabled, timeout_s, max_concurrency)
VALUES
    ('vera', 'torrent', 'Поиск по торрентам', 'http', 'http://torrent-search:8000/mcp',
     'none', TRUE, 40, 2)
ON CONFLICT (project, slug) DO NOTHING;
COMMIT;
