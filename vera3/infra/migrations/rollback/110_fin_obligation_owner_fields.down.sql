-- Откат 110. Без потерь: непустые owner_fields сначала копируются в
-- rollback_110.fin_obligation_owner_fields (id, owner_fields), потом колонка удаляется.
-- Вернуть: накатить 110 и
--   UPDATE fin_obligations o SET owner_fields = r.owner_fields
--   FROM rollback_110.fin_obligation_owner_fields r WHERE r.id = o.id;
-- Если копия прошлого отката не разобрана — стоп.
-- Запуск: docker exec -i vera3-postgres psql -U vera -d vera < infra/migrations/rollback/110_fin_obligation_owner_fields.down.sql

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

DO $$
DECLARE
    edited boolean;
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'public' AND table_name = 'fin_obligations' AND column_name = 'owner_fields') THEN
        SELECT EXISTS (SELECT 1 FROM fin_obligations WHERE owner_fields <> '{}'::jsonb) INTO edited;
        IF edited THEN
            IF to_regclass('rollback_110.fin_obligation_owner_fields') IS NOT NULL THEN
                RAISE EXCEPTION 'rollback_110.fin_obligation_owner_fields уже есть: разберите прошлый откат';
            END IF;
            CREATE SCHEMA IF NOT EXISTS rollback_110;
            CREATE TABLE rollback_110.fin_obligation_owner_fields AS
                SELECT id, owner_fields FROM fin_obligations WHERE owner_fields <> '{}'::jsonb;
            RAISE NOTICE '110: правки владельца сохранены в rollback_110';
        END IF;
        ALTER TABLE fin_obligations DROP COLUMN owner_fields;
    END IF;

    IF to_regclass('public.schema_migrations') IS NOT NULL THEN
        DELETE FROM schema_migrations WHERE version = '110_fin_obligation_owner_fields';
    END IF;
END $$;

COMMIT;
