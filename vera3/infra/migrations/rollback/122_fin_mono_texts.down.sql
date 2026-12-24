-- Откат 122: возвращает тело fin_mirror_mono_month из 095. Документы KV не меняются.
-- description строк Mono станет NULL при следующей записи их месяца, counterparty_raw остаётся.
-- Лежит вне infra/migrations/*.sql: check_migrations.sh и apply_migration.sh видят верхний уровень.
-- Запуск: docker exec -i vera3-postgres psql -U vera -d vera < infra/migrations/rollback/122_fin_mono_texts.down.sql

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE OR REPLACE FUNCTION fin_mirror_mono_month(doc_id text, body jsonb) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    ref text := 'finance_mono_month/' || doc_id;
    v_account bigint;
    v_currency text;
    item record;
    kept text[] := '{}';
BEGIN
    v_account := fin_mono_account(split_part(doc_id, ':', 1));
    SELECT a.currency INTO v_currency FROM fin_accounts a WHERE a.id = v_account;
    FOR item IN SELECT key, value FROM jsonb_each(fin_object(body->'items')) LOOP
        CONTINUE WHEN fin_num(item.value->'amount') IS NULL OR fin_num(item.value->'at') IS NULL
                   OR fin_date(item.value->>'day') IS NULL;
        PERFORM fin_tx_upsert(v_account, 'mono:' || item.key, 'statement',
            to_timestamp(fin_num(item.value->'at')), fin_date(item.value->>'day'),
            fin_num(item.value->'amount'), v_currency, fin_num(item.value->'balance'), NULL,
            item.value, ref);
        kept := kept || ('mono:' || item.key);
    END LOOP;
    DELETE FROM fin_transactions WHERE kv_ref = ref AND NOT external_hash = ANY(kept);
END $$;

DELETE FROM schema_migrations WHERE version = '122_fin_mono_texts';
COMMIT;
