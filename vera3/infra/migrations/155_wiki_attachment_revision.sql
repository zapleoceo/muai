-- breaks-previous-ok: previous versions ignore the nullable upstream revision.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE wiki_attachments ADD COLUMN IF NOT EXISTS revision TEXT;
COMMIT;
