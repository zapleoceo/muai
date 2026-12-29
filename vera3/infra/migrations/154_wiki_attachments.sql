-- Wiki keeps a reference to the canonical asset and section-specific annotations.
-- breaks-previous-ok: additive table, no connector or grant changes.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS wiki_attachments (
    section_id BIGINT NOT NULL REFERENCES wiki_sections (id) ON DELETE CASCADE,
    asset_id TEXT NOT NULL CHECK (length(trim(asset_id)) BETWEEN 1 AND 256),
    revision TEXT NOT NULL CHECK (length(revision) BETWEEN 1 AND 256),
    caption TEXT NOT NULL CHECK (length(caption) <= 1000),
    purpose TEXT NOT NULL CHECK (length(purpose) <= 1000),
    PRIMARY KEY (section_id, asset_id)
);

COMMIT;
