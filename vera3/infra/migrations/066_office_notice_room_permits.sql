BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE office_notice ADD COLUMN IF NOT EXISTS room_allow_after timestamp without time zone;
CREATE TABLE IF NOT EXISTS office_notice_permits (
    request_id varchar(128) PRIMARY KEY,
    event_id bigint NOT NULL,
    fingerprint bytea NOT NULL CHECK (length(fingerprint) = 32),
    verified_at timestamp without time zone NOT NULL
);
COMMIT;
