\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE hub_upstreams ADD COLUMN IF NOT EXISTS torrent_sources jsonb;
COMMIT;
