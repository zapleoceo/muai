-- Apply before the Telegram userbot and bot. Only encrypted chunks, no file paths or filenames.
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE telegram_duet_pending ADD COLUMN IF NOT EXISTS attachment_id TEXT;
ALTER TABLE telegram_duet_pending ADD COLUMN IF NOT EXISTS original_message_id BIGINT;
CREATE TABLE IF NOT EXISTS telegram_duet_upload_parts (
    upload_key VARCHAR(64) NOT NULL,
    part INTEGER NOT NULL,
    sealed TEXT NOT NULL,
    stored_bytes INTEGER NOT NULL,
    expires_at TIMESTAMP NOT NULL,
    pending_id VARCHAR(32),
    PRIMARY KEY (upload_key, part)
);
CREATE INDEX IF NOT EXISTS ix_duet_parts_expiry ON telegram_duet_upload_parts (expires_at);
CREATE INDEX IF NOT EXISTS ix_duet_parts_pending ON telegram_duet_upload_parts (pending_id);
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'vera_ro') THEN
        REVOKE ALL ON telegram_duet_upload_parts FROM vera_ro;
    END IF;
END
$$;
COMMIT;
