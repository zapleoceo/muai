-- Откат 106: убирает только таблицы объяснений; fin_* и остальное не затрагивает.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
DROP TABLE IF EXISTS fin_explanations;
DROP TABLE IF EXISTS fin_explain_rules;
COMMIT;
