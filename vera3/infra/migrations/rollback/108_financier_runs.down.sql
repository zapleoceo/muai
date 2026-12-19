-- Откат 108 (таблицы Финансиста). Лежит вне infra/migrations/*.sql:
-- check_migrations.sh и apply_migration.sh видят только верхний уровень.
--
-- Без потерь: пустые таблицы удаляются; если хоть в одной есть строки, все три целиком (с индексами)
-- переезжают в схему rollback_108 — в public остаётся ровно состояние до 108, данные можно вернуть:
--   ALTER TABLE rollback_108.<t> SET SCHEMA public (financier_runs, financier_suggestions, financier_seen),
--   затем запись 108 в schema_migrations.
-- Если rollback_108 уже хранит прошлый откат — стоп: сначала разобрать его.
-- Запуск: docker exec -i vera3-postgres psql -U vera -d vera < infra/migrations/rollback/108_financier_runs.down.sql

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

DO $$
DECLARE
    tables text[] := ARRAY['financier_runs', 'financier_suggestions', 'financier_seen'];
    t text;
    has_rows boolean := false;
    found boolean;
BEGIN
    FOREACH t IN ARRAY tables LOOP
        IF to_regclass('public.' || t) IS NOT NULL THEN
            EXECUTE format('SELECT EXISTS (SELECT 1 FROM public.%I)', t) INTO found;
            has_rows := has_rows OR found;
        END IF;
    END LOOP;

    IF has_rows THEN
        CREATE SCHEMA IF NOT EXISTS rollback_108;
        FOREACH t IN ARRAY tables LOOP
            IF to_regclass('rollback_108.' || t) IS NOT NULL THEN
                RAISE EXCEPTION 'rollback_108.% уже есть: разберите прошлый откат', t;
            END IF;
        END LOOP;
        FOREACH t IN ARRAY tables LOOP
            IF to_regclass('public.' || t) IS NOT NULL THEN
                EXECUTE format('ALTER TABLE public.%I SET SCHEMA rollback_108', t);
            END IF;
        END LOOP;
        RAISE NOTICE '108: таблицы с данными перенесены в rollback_108';
    ELSE
        FOREACH t IN ARRAY tables LOOP
            EXECUTE format('DROP TABLE IF EXISTS public.%I', t);
        END LOOP;
    END IF;

    IF to_regclass('public.schema_migrations') IS NOT NULL THEN
        DELETE FROM schema_migrations WHERE version = '108_financier_runs';
    END IF;
END $$;

COMMIT;
