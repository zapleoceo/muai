-- Откат 110: снимает только индекс; строки fin_tx_links не затрагиваются.
-- Лежит вне infra/migrations/*.sql: check_migrations.sh и apply_migration.sh видят верхний уровень.
-- Запуск: docker exec -i vera3-postgres psql -U vera -d vera < infra/migrations/rollback/110_fin_tx_links_one_receipt.down.sql

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
DROP INDEX IF EXISTS ux_fin_tx_links_one_receipt;
DELETE FROM schema_migrations WHERE version = '110_fin_tx_links_one_receipt';
COMMIT;
