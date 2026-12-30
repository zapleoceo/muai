-- destructive-ok: remove only the retired, disabled probe client requested by the owner.
-- Rollback requires the database backup taken before deployment.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
DELETE FROM hub_agents WHERE name = 'probe' AND enabled IS FALSE;
COMMIT;
