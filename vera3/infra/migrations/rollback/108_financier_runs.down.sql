-- Откат 108 (журнал прогонов Финансиста). Лежит вне infra/migrations/*.sql:
-- check_migrations.sh и apply_migration.sh видят только верхний уровень.
--
-- Без потерь: пустая таблица удаляется; если в ней есть строки, она целиком переезжает
-- в схему rollback_108 — в public остаётся ровно состояние до 108, данные можно вернуть:
--   ALTER TABLE rollback_108.financier_runs SET SCHEMA public, затем запись 108 в schema_migrations.
-- Если rollback_108 уже хранит прошлый откат — стоп: сначала разобрать его.
-- Запуск: docker exec -i vera3-postgres psql -U vera -d vera < infra/migrations/rollback/108_financier_runs.down.sql

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

DO $$
DECLARE
    found boolean := false;
BEGIN
    IF to_regclass('public.financier_runs') IS NOT NULL THEN
        SELECT EXISTS (SELECT 1 FROM public.financier_runs) INTO found;
        IF found THEN
            CREATE SCHEMA IF NOT EXISTS rollback_108;
            IF to_regclass('rollback_108.financier_runs') IS NOT NULL THEN
                RAISE EXCEPTION 'rollback_108.financier_runs уже есть: разберите прошлый откат';
            END IF;
            ALTER TABLE public.financier_runs SET SCHEMA rollback_108;
            RAISE NOTICE '108: financier_runs с данными перенесена в rollback_108';
        ELSE
            DROP TABLE public.financier_runs;
        END IF;
    END IF;

    IF to_regclass('public.schema_migrations') IS NOT NULL THEN
        DELETE FROM schema_migrations WHERE version = '108_financier_runs';
    END IF;
END $$;

COMMIT;
