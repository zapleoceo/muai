-- Confirmed effort only. Pending estimates belong to their individual handoff_offer events.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE room_tasks ADD COLUMN IF NOT EXISTS estimate_hours double precision
    CHECK (estimate_hours > 0 AND estimate_hours < 'Infinity'::double precision);

COMMIT;
