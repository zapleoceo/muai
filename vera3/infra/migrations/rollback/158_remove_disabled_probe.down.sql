-- Restore the retired client's exact record only from the pre-deployment database backup.
-- Never mint a replacement token or reactivate the client during rollback.
\set ON_ERROR_STOP on
DO $$ BEGIN
    RAISE EXCEPTION '158 requires restoration from the pre-deployment database backup';
END $$;
