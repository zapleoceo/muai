\set ON_ERROR_STOP on
BEGIN;
DELETE FROM agent_defs a WHERE a.agent_def_id = 'staff-torrent-search'
AND a.version = 1 AND a.changed_by = 'migration-159' AND NOT a.active
AND NOT EXISTS (SELECT 1 FROM agent_defs b WHERE b.agent_def_id = a.agent_def_id AND b.version > 1);
COMMIT;
