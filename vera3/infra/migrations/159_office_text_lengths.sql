-- Authored task text is TEXT; remove the obsolete editorial ceiling.
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE room_tasks DROP CONSTRAINT IF EXISTS ck_room_tasks_next_action_len;
INSERT INTO schema_migrations (version, note)
VALUES ('159_office_text_lengths', 'Remove the task next-action text ceiling')
ON CONFLICT (version) DO NOTHING;
COMMIT;
