-- Откат 155: удалённые строки staff-pulse восстанавливаются только из копии базы, снятой перед миграцией
-- (docs/deploy-ops.md, «Копия перед миграциями»). Здесь снимается лишь отметка о накате.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
DELETE FROM schema_migrations WHERE version = '155_remove_staff_pulse';
COMMIT;
