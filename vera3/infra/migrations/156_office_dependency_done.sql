-- Wake the office after a task commits done, regardless of which completion route wrote it.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE OR REPLACE FUNCTION office_dependency_done_notify() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('office_dependency_done', json_build_array(NEW.room, NEW.task_id)::text);
    RETURN NEW;
END;
$$;

CREATE OR REPLACE TRIGGER office_dependency_done
AFTER UPDATE OF status ON room_tasks
FOR EACH ROW WHEN (NEW.status = 'done' AND OLD.status IS DISTINCT FROM NEW.status)
EXECUTE FUNCTION office_dependency_done_notify();

COMMIT;
