-- Откат 144: прежние состояния и прежний триггер. Неотправленное возвращается в pending, прежний код его
-- не рассылает. Переданное в исходящие считается исходом unknown: повторно оно не уйдёт.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

UPDATE office_notice SET state='pending', body=NULL, permit_until=NULL WHERE state IN ('digest','closed');
UPDATE office_notice SET state='unknown' WHERE state='queued';
ALTER TABLE office_notice DROP CONSTRAINT IF EXISTS office_notice_state_check;
ALTER TABLE office_notice ADD CONSTRAINT office_notice_state_check CHECK (
    state IN ('pending','ready','sending','sent','unknown','rejected'));
ALTER TABLE office_notice DROP COLUMN IF EXISTS mail_key;
ALTER TABLE office_notice DROP COLUMN IF EXISTS reason;

CREATE OR REPLACE FUNCTION office_notice_on_done() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.room = 'main' AND NEW.kind = 'done' AND NEW.task_id NOT LIKE 'help-%'
       AND NOT (COALESCE(NEW.data, '{}'::jsonb) ?| ARRAY['receipt_id','attestation_event_id'])
       AND EXISTS (SELECT 1 FROM room_tasks t WHERE t.room=NEW.room AND t.task_id=NEW.task_id
                   AND NOT EXISTS (
                     SELECT 1 FROM jsonb_array_elements(COALESCE(t.refs,'[]'::jsonb)) r
                     WHERE r->>'kind' IN ('voice_event','voice_command')))
       AND NOT EXISTS (SELECT 1 FROM voice_command_queue v WHERE v.task_id=NEW.task_id)
    THEN
        INSERT INTO office_notice(event_id,task_id) VALUES (NEW.id,NEW.task_id)
            ON CONFLICT (task_id) DO UPDATE SET event_id=EXCLUDED.event_id,
                state='pending',body=NULL,permit_until=NULL
                WHERE office_notice.state IN ('pending','ready','rejected')
                  AND office_notice.event_id < EXCLUDED.event_id;
    END IF;
    RETURN NEW;
END $$;

DELETE FROM schema_migrations WHERE version = '144_office_notice_digest';
COMMIT;
