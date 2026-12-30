\set ON_ERROR_STOP on
BEGIN;
CREATE TABLE IF NOT EXISTS nas_delivery (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    torrent_url text NOT NULL UNIQUE,
    status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','delivered','error')),
    error text
);
COMMIT;
