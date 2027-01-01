-- Убирает только запись, которую завела миграция 169. Отметка в schema_migrations остаётся:
-- без неё следующая выкладка завела бы агента снова.
\set ON_ERROR_STOP on
BEGIN;
DELETE FROM hub_agents WHERE name = 'codex-cloud' AND note LIKE '%(миграция 169)';
COMMIT;
