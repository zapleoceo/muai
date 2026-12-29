\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE wiki_attachments DROP COLUMN IF EXISTS revision;
COMMIT;
