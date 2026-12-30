\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE hub_upstreams DROP COLUMN IF EXISTS torrent_sources;
DELETE FROM schema_migrations WHERE version = '159_torrent_sources';
COMMIT;
