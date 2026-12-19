-- Откат 101 (обязательства и план платежей). Лежит вне infra/migrations/*.sql:
-- check_migrations.sh и apply_migration.sh видят только верхний уровень.
--
-- Без потерь: пустые таблицы удаляются; если в любой из них есть строки, все
-- четыре целиком (с ключами и связями) переезжают в схему rollback_101 — в
-- public остаётся ровно состояние до 101, а данные можно вернуть обратно:
--   ALTER TABLE rollback_101.<t> SET SCHEMA public  (fin_parties, fin_obligations,
--   fin_obligation_sources, fin_plan_items), затем запись 101 в schema_migrations.
-- Если rollback_101 уже хранит прошлый откат — стоп: сначала разобрать его.
-- KV и таблицы 094/095 не трогаются: перенос в 101 их не менял.
-- Запуск: docker exec -i vera3-postgres psql -U vera -d vera < infra/migrations/rollback/101_fin_obligations.down.sql

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

DO $$
DECLARE
    tables text[] := ARRAY['fin_plan_items', 'fin_obligation_sources', 'fin_obligations', 'fin_parties'];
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
        CREATE SCHEMA IF NOT EXISTS rollback_101;
        FOREACH t IN ARRAY tables LOOP
            IF to_regclass('rollback_101.' || t) IS NOT NULL THEN
                RAISE EXCEPTION 'rollback_101.% уже есть: разберите прошлый откат', t;
            END IF;
        END LOOP;
        FOREACH t IN ARRAY tables LOOP
            IF to_regclass('public.' || t) IS NOT NULL THEN
                EXECUTE format('ALTER TABLE public.%I SET SCHEMA rollback_101', t);
            END IF;
        END LOOP;
        RAISE NOTICE '101: таблицы с данными перенесены в rollback_101';
    ELSE
        FOREACH t IN ARRAY tables LOOP
            EXECUTE format('DROP TABLE IF EXISTS public.%I', t);
        END LOOP;
    END IF;

    IF to_regclass('public.schema_migrations') IS NOT NULL THEN
        DELETE FROM schema_migrations WHERE version = '101_fin_obligations';
    END IF;
END $$;

COMMIT;
