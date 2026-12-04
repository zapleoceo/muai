-- Ordinary Office closures only. Install before enabling the bot consumer.
BEGIN;
SET LOCAL lock_timeout = '5s';
CREATE TABLE IF NOT EXISTS office_notice (
    event_id bigint PRIMARY KEY,
    task_id varchar(128) NOT NULL UNIQUE,
    state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','ready','sending','sent','unknown','rejected')),
    attempts smallint NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 3),
    body text,
    permit_until timestamptz,
    message_id bigint UNIQUE CHECK (message_id > 0)
);
CREATE INDEX IF NOT EXISTS office_notice_ready ON office_notice(event_id) WHERE state='ready';
CREATE OR REPLACE FUNCTION office_notice_on_done() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.room = 'main' AND NEW.kind = 'done' AND NEW.task_id NOT LIKE 'help-%'
       AND NOT (COALESCE(NEW.data, '{}'::jsonb) ?| ARRAY['receipt_id','attestation_event_id'])
       AND EXISTS (SELECT 1 FROM room_tasks t WHERE t.room=NEW.room AND t.task_id=NEW.task_id
                   AND t.status='done' AND NOT EXISTS (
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
DROP TRIGGER IF EXISTS office_ordinary_done ON room_task_events;
CREATE TRIGGER office_ordinary_done AFTER INSERT ON room_task_events
    FOR EACH ROW WHEN (NEW.kind='done') EXECUTE FUNCTION office_notice_on_done();
COMMIT;
