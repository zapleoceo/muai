-- Откат 130: возвращает тела fin_mono_account и fin_mirror_mono из 095.
-- Владельцем счетов снова станет имя подключения при следующей записи его документа.
-- Настройку подключения снимает `mono_owner <подключение> other`; её лучше снять до отката.
-- Лежит вне infra/migrations/*.sql: check_migrations.sh и apply_migration.sh видят верхний уровень.
-- Запуск: docker exec -i vera3-postgres psql -U vera -d vera < infra/migrations/rollback/130_fin_mono_owner.down.sql

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE OR REPLACE FUNCTION fin_mono_account(account_key text) RETURNS bigint
LANGUAGE plpgsql AS $$
DECLARE
    doc record;
    a jsonb;
BEGIN
    SELECT id, body->'accounts'->account_key AS acc INTO doc FROM console_studio_items
    WHERE kind = 'finance_mono' AND jsonb_typeof(body->'accounts'->account_key) = 'object'
    LIMIT 1;
    a := doc.acc;
    IF a IS NULL OR coalesce(a->>'account', '') = '' THEN
        RETURN fin_account_upsert('mono', 'mono · ' || left(account_key, 6), NULL, NULL, 'card',
                                  'mono:' || account_key);
    END IF;
    RETURN fin_account_upsert('mono', a->>'account', a->>'currency', doc.id, 'card',
                              'mono:' || account_key, NOT coalesce((a->>'active')::boolean, true));
END $$;

CREATE OR REPLACE FUNCTION fin_mirror_mono(doc_id text, body jsonb) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    acc record;
BEGIN
    FOR acc IN SELECT key, value FROM jsonb_each(fin_object(body->'accounts')) LOOP
        CONTINUE WHEN jsonb_typeof(acc.value) <> 'object' OR coalesce(acc.value->>'account', '') = '';
        PERFORM fin_account_upsert('mono', acc.value->>'account', acc.value->>'currency', doc_id, 'card',
                                   'mono:' || acc.key, NOT coalesce((acc.value->>'active')::boolean, true));
    END LOOP;
    INSERT INTO fin_sync_state AS s (source, scope, endpoint, kv, last_ok_at)
    VALUES ('mono', doc_id, 'statement', body - 'encrypted',
            CASE WHEN fin_num(body->'last') IS NOT NULL
                 THEN to_timestamp(fin_num(body->'last')) AT TIME ZONE 'UTC' END)
    ON CONFLICT (source, scope, endpoint) DO UPDATE SET
        kv = EXCLUDED.kv, last_ok_at = coalesce(EXCLUDED.last_ok_at, s.last_ok_at),
        updated_at = now() AT TIME ZONE 'UTC';
END $$;

DROP FUNCTION IF EXISTS fin_mono_owner(text, jsonb);
DELETE FROM schema_migrations WHERE version = '130_fin_mono_owner';
COMMIT;
