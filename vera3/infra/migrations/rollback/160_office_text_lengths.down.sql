-- NOT VALID preserves long tasks already accepted; rollback never truncates data.
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE room_tasks DROP CONSTRAINT IF EXISTS ck_room_tasks_next_action_len;
ALTER TABLE room_tasks ADD CONSTRAINT ck_room_tasks_next_action_len
    CHECK (char_length(next_action) <= 2000) NOT VALID;
DELETE FROM schema_migrations WHERE version = '160_office_text_lengths';
COMMIT;
