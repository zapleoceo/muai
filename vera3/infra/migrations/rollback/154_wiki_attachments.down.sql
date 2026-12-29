\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
DROP TABLE IF EXISTS wiki_attachments;
COMMIT;
