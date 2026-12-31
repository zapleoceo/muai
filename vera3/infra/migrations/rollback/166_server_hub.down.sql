\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
DELETE FROM hub_upstreams WHERE project = 'vera' AND slug = 'server';
DROP SCHEMA IF EXISTS office_ro CASCADE;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'vera_office_ro') THEN
        DROP OWNED BY vera_office_ro;
        DROP ROLE vera_office_ro;
    END IF;
END
$$;
DELETE FROM schema_migrations WHERE version = '166_server_hub';
COMMIT;
