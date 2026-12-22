-- 121: описание и контрагент операций Mono в fin_transactions.
--
-- Синхронизация кладёт в документ finance_mono_month поля банка `description` и
-- `counterparty` (counterName). Зеркало 095 писало description = NULL и не знало
-- контрагента. Меняется только тело fin_mirror_mono_month: та же строка по
-- external_hash, новых строк и проводок нет. Статус, категория и объяснение
-- (ответы владельца) не затрагиваются. updated_at растёт, только если значение
-- изменилось; повтор той же выписки его не трогает.
--
-- Повторный накат 095 вернёт старую функцию: после него накатить этот файл снова.
-- Данные до выпуска кода полей не содержат, поэтому накат сам по себе их не меняет.
-- Откат: infra/migrations/rollback/121_fin_mono_texts.down.sql
-- Накат: scripts/apply_migration.sh infra/migrations/121_fin_mono_texts.sql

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
    counterparty text;
    kept text[] := '{}';
BEGIN
    v_account := fin_mono_account(split_part(doc_id, ':', 1));
    SELECT a.currency INTO v_currency FROM fin_accounts a WHERE a.id = v_account;
    FOR item IN SELECT key, value FROM jsonb_each(fin_object(body->'items')) LOOP
        CONTINUE WHEN fin_num(item.value->'amount') IS NULL OR fin_num(item.value->'at') IS NULL
                   OR fin_date(item.value->>'day') IS NULL;
        PERFORM fin_tx_upsert(v_account, 'mono:' || item.key, 'statement',
            to_timestamp(fin_num(item.value->'at')), fin_date(item.value->>'day'),
            fin_num(item.value->'amount'), v_currency, fin_num(item.value->'balance'),
            nullif(item.value->>'description', ''),
            item.value, ref);
        counterparty := nullif(item.value->>'counterparty', '');
        IF counterparty IS NOT NULL THEN
            UPDATE fin_transactions t SET counterparty_raw = counterparty, updated_at = now() AT TIME ZONE 'UTC'
            WHERE t.external_hash = 'mono:' || item.key AND t.counterparty_raw IS DISTINCT FROM counterparty;
        END IF;
        kept := kept || ('mono:' || item.key);
    END LOOP;
    DELETE FROM fin_transactions WHERE kv_ref = ref AND NOT external_hash = ANY(kept);
END $$;

-- Код мог выйти раньше наката: тексты из уже записанных документов переносятся сразу, но только два
-- текстовых поля у существующей операции того же счёта и того же месяца. Зеркало месяца здесь не
-- вызывается: при разошедшихся данных оно правило бы суммы и баланс, вставляло и удаляло строки.
-- FOR SHARE: синхронизация не перепишет документ, пока переносится его прочитанная версия.
SELECT count(*) FROM (SELECT id FROM console_studio_items WHERE kind = 'finance_mono_month' ORDER BY id FOR SHARE) d;
UPDATE fin_transactions t
SET description = coalesce(src.description, t.description),
    counterparty_raw = coalesce(src.counterparty, t.counterparty_raw),
    updated_at = now() AT TIME ZONE 'UTC'
FROM (
    SELECT 'finance_mono_month/' || d.id AS ref, 'mono:' || split_part(d.id, ':', 1) AS account,
           'mono:' || i.key AS hash, nullif(i.value->>'description', '') AS description,
           nullif(i.value->>'counterparty', '') AS counterparty
    FROM console_studio_items d CROSS JOIN LATERAL jsonb_each(fin_object(d.body->'items')) i
    WHERE d.kind = 'finance_mono_month'
) src
JOIN fin_accounts a ON a.external_hash = src.account AND a.source = 'mono'
WHERE t.external_hash = src.hash AND t.account_id = a.id AND t.kv_ref = src.ref AND t.op_type = 'statement'
  AND (t.description, t.counterparty_raw) IS DISTINCT FROM
      (coalesce(src.description, t.description), coalesce(src.counterparty, t.counterparty_raw));

COMMIT;
