\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
DELETE FROM hub_upstreams WHERE project = 'vera' AND slug = 'torrent'
    AND url = 'http://torrent-search:8000/mcp' AND auth_kind = 'none';
DELETE FROM schema_migrations WHERE version = '157_torrent_search';
COMMIT;
