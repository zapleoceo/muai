-- Stop new uploads and let in-flight sends settle before downgrading. Never send just a caption.
BEGIN;
UPDATE telegram_duet_pending SET status='revoked', text=NULL
 WHERE attachment_id IS NOT NULL AND status IN ('checking','pending','approved','own_queued');
UPDATE telegram_duet_pending SET status='unknown', text=NULL
 WHERE attachment_id IS NOT NULL AND status IN ('own_sending','sending');
DROP TABLE IF EXISTS telegram_duet_upload_parts;
ALTER TABLE telegram_duet_pending DROP COLUMN IF EXISTS attachment_id;
ALTER TABLE telegram_duet_pending DROP COLUMN IF EXISTS original_message_id;
DELETE FROM schema_migrations WHERE version='152_telegram_uploads';
COMMIT;
