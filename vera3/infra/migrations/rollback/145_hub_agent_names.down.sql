-- Откат 145. Снимает только запись в учёте. Имена не возвращаются: X и `hub/X` — один агент, и после наката
-- его прежние записи не отличить от новых. Прежний код читает их как записи X, они не теряются.

\set ON_ERROR_STOP on
BEGIN;
DELETE FROM schema_migrations WHERE version = '145_hub_agent_names';
COMMIT;
