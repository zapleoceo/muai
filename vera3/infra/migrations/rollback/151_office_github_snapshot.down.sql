-- After rolling back both processes. Only a rebuildable cache.
BEGIN;
DROP TABLE IF EXISTS office_github_snapshot;
COMMIT;
