-- Forward-only cutover. Job IDs match the existing receipt key; the source
-- fingerprint disambiguates accounts without retaining any account value.
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE INDEX IF NOT EXISTS ix_studio_inbox_due ON console_studio_items
    (kind, (body->>'due'), id) WHERE body->>'due' IS NOT NULL;

CREATE OR REPLACE FUNCTION inbox_dispatch_enqueue() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    job_kind text;
    job_id text;
    details jsonb;
    stamp text := to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US');
BEGIN
    IF NOT EXISTS (SELECT FROM console_studio_items WHERE kind='inbox' AND id='config'
                   AND body->>'enabled'='true' AND body->>'fast_dispatch'='true') THEN
        RETURN NEW;
    END IF;
    IF TG_TABLE_NAME = 'events' THEN
        job_kind := 'inbox_job';
        job_id := NEW.id::text;
        details := jsonb_build_object('key', encode(sha256(convert_to(
            jsonb_build_array(NEW.source, NEW.account, NEW.source_event_id)::text, 'UTF8')), 'hex'));
    ELSIF NEW.kind = 'created' THEN
        job_kind := 'inbox_delivery';
        job_id := NEW.id::text;
        details := jsonb_build_object('room', NEW.room, 'task', NEW.task_id);
    ELSE
        -- No task payload is sent to listeners, including on offer acceptance.
        PERFORM pg_notify('inbox_dispatch', '');
        RETURN NEW;
    END IF;
    INSERT INTO console_studio_items(kind,id,body)
    VALUES (job_kind,job_id,details || jsonb_build_object(
        'id', job_id, 'due', stamp, 'at', stamp, 'state', 'queued'))
    ON CONFLICT (kind,id) DO NOTHING;
    IF FOUND THEN
        PERFORM pg_notify('inbox_dispatch', '');
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE TRIGGER inbox_dispatch_event AFTER INSERT ON events
FOR EACH ROW EXECUTE FUNCTION inbox_dispatch_enqueue();

CREATE OR REPLACE TRIGGER inbox_dispatch_task AFTER INSERT ON room_task_events
FOR EACH ROW WHEN (NEW.kind IN ('created','claimed','offer_accepted','handoff_accept'))
EXECUTE FUNCTION inbox_dispatch_enqueue();
COMMIT;
