-- Apply before the dashboard and watchdog. Public revision facts only.
BEGIN;
CREATE TABLE IF NOT EXISTS office_github_snapshot (
    repo VARCHAR(64) NOT NULL,
    number INTEGER NOT NULL,
    attempted TIMESTAMP NOT NULL,
    checked TIMESTAMP,
    facts JSONB,
    PRIMARY KEY (repo, number)
);
COMMIT;
