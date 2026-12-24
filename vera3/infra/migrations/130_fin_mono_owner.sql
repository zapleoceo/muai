-- 130: владелец счетов Mono берётся из настройки подключения.
--
-- Карта может быть оформлена на другого человека, а деньги на ней — владельца.
-- Это решение хранится в документе finance_mono полем account_owner = 'self'
-- (ставит dashboard.console.finance.mono_owner). Зеркало 095 писало в
-- fin_accounts.owner имя документа и возвращало его при каждой синхронизации.
-- Меняются только тела fin_mono_account и fin_mirror_mono. Без настройки
-- владелец прежний, поэтому накат сам по себе данных не меняет.
--
-- Повторный накат 095 вернёт старые функции: после него накатить 122 и этот файл.
-- Откат: infra/migrations/rollback/130_fin_mono_owner.down.sql
-- Накат: scripts/apply_migration.sh infra/migrations/130_fin_mono_owner.sql

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE OR REPLACE FUNCTION fin_mono_owner(doc_id text, body jsonb) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN body->>'account_owner' = 'self' THEN 'self' ELSE doc_id END
$$;

CREATE OR REPLACE FUNCTION fin_mono_account(account_key text) RETURNS bigint
LANGUAGE plpgsql AS $$
DECLARE
    doc record;
    a jsonb;
BEGIN
    SELECT fin_mono_owner(id, body) AS owner, body->'accounts'->account_key AS acc INTO doc FROM console_studio_items
    WHERE kind = 'finance_mono' AND jsonb_typeof(body->'accounts'->account_key) = 'object'
    LIMIT 1;
    a := doc.acc;
    IF a IS NULL OR coalesce(a->>'account', '') = '' THEN
        RETURN fin_account_upsert('mono', 'mono · ' || left(account_key, 6), NULL, NULL, 'card',
                                  'mono:' || account_key);
    END IF;
    RETURN fin_account_upsert('mono', a->>'account', a->>'currency', doc.owner, 'card',
                              'mono:' || account_key, NOT coalesce((a->>'active')::boolean, true));
END $$;

CREATE OR REPLACE FUNCTION fin_mirror_mono(doc_id text, body jsonb) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    acc record;
BEGIN
    FOR acc IN SELECT key, value FROM jsonb_each(fin_object(body->'accounts')) LOOP
        CONTINUE WHEN jsonb_typeof(acc.value) <> 'object' OR coalesce(acc.value->>'account', '') = '';
        PERFORM fin_account_upsert('mono', acc.value->>'account', acc.value->>'currency',
                                   fin_mono_owner(doc_id, body), 'card',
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

-- Настройку могли поставить раньше наката.
UPDATE fin_accounts a SET owner = 'self', updated_at = now() AT TIME ZONE 'UTC'
FROM console_studio_items d
WHERE d.kind = 'finance_mono' AND fin_mono_owner(d.id, d.body) = 'self'
  AND a.source = 'mono' AND a.provider_ref LIKE 'mono:%'
  AND jsonb_exists(fin_object(d.body->'accounts'), substr(a.provider_ref, 6))
  AND a.owner IS DISTINCT FROM 'self';

COMMIT;
