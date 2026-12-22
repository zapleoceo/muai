-- 105 (откат): убрать таблицу тени Сервер-диспетчера, не теряя замеры.
-- Таблица уходит в dispatcher_shadow_105_saved вместе с первичным ключом и индексом (новые имена,
-- чтобы повторный накат 105 создал их заново без конфликта). Повторный откат дописывает остаток в
-- сохранённую таблицу и убирает рабочую. Строка 105 в schema_migrations удаляется: накат 105
-- после отката идёт заново и чисто.
-- Перед откатом: DISPATCHER_MODE=off (или убрать профиль dispatcher), иначе служба упадёт на записи.
-- Накат: docker exec -i vera3-postgres psql -U vera -d vera -v ON_ERROR_STOP=1 < infra/rollback/105_dispatcher_shadow_down.sql
-- Сохранённую таблицу удалять отдельно, решением владельца.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

DO $$
BEGIN
    IF to_regclass('public.dispatcher_shadow') IS NOT NULL THEN
        IF to_regclass('public.dispatcher_shadow_105_saved') IS NULL THEN
            ALTER TABLE dispatcher_shadow RENAME TO dispatcher_shadow_105_saved;
            ALTER INDEX IF EXISTS dispatcher_shadow_pkey RENAME TO dispatcher_shadow_105_saved_pkey;
            ALTER INDEX IF EXISTS ix_dispatcher_shadow_decided RENAME TO ix_dispatcher_shadow_105_saved_decided;
        ELSE
            INSERT INTO dispatcher_shadow_105_saved SELECT * FROM dispatcher_shadow
            ON CONFLICT (item_id) DO NOTHING;
            DROP TABLE dispatcher_shadow;
        END IF;
    END IF;
END $$;

DELETE FROM schema_migrations WHERE version = '105_dispatcher_shadow';

COMMIT;
