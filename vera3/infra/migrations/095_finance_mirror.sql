-- 095: двойная запись Финансов (T1 §8.1, §10, часть F1).
--
-- Документы finance, finance_balances, finance_mono, finance_mono_month и
-- finance_bybit пишут пульт (ручные записи, остатки) и синхронизации Mono и
-- Bybit — в процессе пульта или в службе vera3-finance. Зеркалим их
-- триггером, как Входящие в 091: копия пишется в той же транзакции, что и
-- документ, и ни один писатель KV её не обходит.
--
-- Счёт определяется так же, как в KV (валюта + имя без учёта регистра);
-- операции Mono и карты Bybit привязываются к счёту по имени из finance_mono
-- и к счёту «Bybit» в USD. Строки копии помнят документ (kv_ref): при новой
-- версии документа лишние строки удаляются, остальные обновляются на месте,
-- поэтому id операций и связи fin_tx_links не теряются.
--
-- Сбой зеркала не откатывает запись KV: старые документы бывают любой формы,
-- разбор значений безопасный, ошибка копии — WARNING в журнал Postgres.
-- Пропуск находит finance_parity(), чинит SELECT finance_resync().
--
-- Затем идемпотентный перенос накопленного и сверка: миграция падает, если
-- число остатков и операций или суммы остатков по дням разошлись.
--
-- Откат (вернуть только KV, данные не трогать):
--   DROP TRIGGER IF EXISTS fin_mirror_ins ON console_studio_items;
--   DROP TRIGGER IF EXISTS fin_mirror_upd ON console_studio_items;
--   DROP TRIGGER IF EXISTS fin_mirror_del ON console_studio_items;
-- Включение обратно — повторный накат этого файла.
--
-- Только добавляет; console_studio_items не меняется.
-- Накат после 094: scripts/apply_migration.sh infra/migrations/095_finance_mirror.sql

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE OR REPLACE FUNCTION fin_num(raw jsonb) RETURNS numeric
LANGUAGE plpgsql IMMUTABLE AS $$
BEGIN
    IF raw IS NULL OR jsonb_typeof(raw) NOT IN ('string', 'number') THEN
        RETURN NULL;
    END IF;
    RETURN (raw #>> '{}')::numeric;
EXCEPTION WHEN others THEN
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION fin_date(raw text) RETURNS date
LANGUAGE plpgsql IMMUTABLE AS $$
BEGIN
    RETURN raw::date;
EXCEPTION WHEN others THEN
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION fin_tstz(raw text) RETURNS timestamptz
LANGUAGE plpgsql STABLE AS $$
BEGIN
    RETURN raw::timestamptz;
EXCEPTION WHEN others THEN
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION fin_array(raw jsonb) RETURNS jsonb
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN jsonb_typeof(raw) = 'array' THEN raw ELSE '[]'::jsonb END
$$;

CREATE OR REPLACE FUNCTION fin_object(raw jsonb) RETURNS jsonb
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN jsonb_typeof(raw) = 'object' THEN raw ELSE '{}'::jsonb END
$$;

CREATE OR REPLACE FUNCTION fin_account_key(currency text, name text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT 'name:' || coalesce(upper(currency), '') || ':' || lower(name)
$$;

CREATE OR REPLACE FUNCTION fin_account_upsert(p_source text, p_name text, p_currency text,
                                              p_owner text, p_kind text, p_ref text,
                                              p_archived boolean DEFAULT NULL) RETURNS bigint
LANGUAGE plpgsql AS $$
DECLARE
    v_account bigint;
BEGIN
    INSERT INTO fin_accounts AS a (source, external_hash, provider_ref, owner, name, currency, kind, archived)
    VALUES (p_source, coalesce(p_ref, fin_account_key(p_currency, p_name)), p_ref, p_owner, p_name, upper(p_currency),
            p_kind, coalesce(p_archived, false))
    ON CONFLICT (external_hash) DO UPDATE SET
        name = EXCLUDED.name,
        source = CASE WHEN EXCLUDED.source = 'manual' THEN a.source ELSE EXCLUDED.source END,
        kind = CASE WHEN EXCLUDED.source = 'manual' THEN a.kind ELSE EXCLUDED.kind END,
        provider_ref = coalesce(EXCLUDED.provider_ref, a.provider_ref),
        owner = coalesce(EXCLUDED.owner, a.owner),
        archived = coalesce(p_archived, a.archived),
        updated_at = now() AT TIME ZONE 'UTC'
    RETURNING id INTO v_account;
    RETURN v_account;
END $$;

-- Текущий ключ Bybit: остаток «Bybit» в USD пишет только он. В KV это один
-- ряд на все ключи, поэтому после смены профиля ряд остатков переходит к
-- счёту нового ключа; операции старого ключа остаются на его счёте.
CREATE OR REPLACE FUNCTION fin_bybit_ref() RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT 'bybit:' || id FROM console_studio_items
    WHERE kind = 'finance_bybit' AND position('/' in id) = 0
    ORDER BY body->>'last_sync' DESC NULLS LAST LIMIT 1
$$;

CREATE OR REPLACE FUNCTION fin_bybit_account() RETURNS bigint
LANGUAGE sql AS $$
    SELECT fin_account_upsert('bybit', 'Bybit', 'USD', NULL, 'exchange', fin_bybit_ref())
$$;

-- Точка остатка KV → ключ счёта: у Mono и Bybit — провайдер и область, иначе валюта и имя.
CREATE OR REPLACE FUNCTION fin_point_is_bybit(doc_id text, p jsonb) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $$
    SELECT NOT p ? 'mono' AND p->>'provider' = 'bybit' AND lower(p->>'account') = 'bybit'
           AND upper(doc_id) = 'USD'
$$;

CREATE OR REPLACE FUNCTION fin_point_ref(doc_id text, p jsonb) RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN p ? 'mono' THEN 'mono:' || nullif(p->>'mono', '')
                WHEN fin_point_is_bybit(doc_id, p) THEN fin_bybit_ref() END
$$;

CREATE OR REPLACE FUNCTION fin_point_source(p jsonb) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN p ? 'mono' THEN 'mono' WHEN p->>'provider' = 'bybit' THEN 'bybit' ELSE 'manual' END
$$;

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

CREATE OR REPLACE FUNCTION fin_mirror_balances(doc_id text, body jsonb) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    p jsonb;
    v_account bigint;
    point_source text;
    point_day date;
BEGIN
    DELETE FROM fin_balances WHERE kv_ref = doc_id;
    FOR p IN SELECT value FROM jsonb_array_elements(fin_array(body->'snapshots')) LOOP
        point_day := fin_date(p->>'day');
        CONTINUE WHEN point_day IS NULL OR coalesce(p->>'account', '') = '';
        point_source := fin_point_source(p);
        IF fin_point_is_bybit(doc_id, p) THEN
            v_account := fin_bybit_account();
        ELSE
            v_account := fin_account_upsert(point_source, p->>'account', doc_id, NULL,
                CASE point_source WHEN 'mono' THEN 'card' WHEN 'bybit' THEN 'exchange' ELSE 'manual' END,
                fin_point_ref(doc_id, p));
        END IF;
        INSERT INTO fin_balances AS b (account_id, day, amount, source, estimated, observed_at, kv_ref)
        VALUES (v_account, point_day, fin_num(p->'balance'), point_source,
                coalesce((p->>'estimated')::boolean, false), fin_tstz(p->>'observed_at'), doc_id)
        ON CONFLICT (account_id, day) DO UPDATE SET
            amount = EXCLUDED.amount, source = EXCLUDED.source, estimated = EXCLUDED.estimated,
            observed_at = EXCLUDED.observed_at, kv_ref = EXCLUDED.kv_ref,
            captured_at = now() AT TIME ZONE 'UTC';
    END LOOP;
END $$;

CREATE OR REPLACE FUNCTION fin_tx_upsert(p_account bigint, p_hash text, p_type text, p_at timestamptz,
                                         p_day date, p_amount numeric, p_currency text,
                                         p_balance numeric, p_description text, p_raw jsonb,
                                         p_ref text) RETURNS void
LANGUAGE sql AS $$
    INSERT INTO fin_transactions AS t (account_id, external_hash, op_type, at, day, amount, currency,
                                       balance_after, description, raw, kv_ref)
    VALUES (p_account, p_hash, p_type, p_at, p_day, p_amount, p_currency, p_balance, p_description,
            p_raw, p_ref)
    ON CONFLICT (external_hash) DO UPDATE SET
        account_id = EXCLUDED.account_id, op_type = EXCLUDED.op_type, at = EXCLUDED.at,
        day = EXCLUDED.day, amount = EXCLUDED.amount, currency = EXCLUDED.currency,
        balance_after = EXCLUDED.balance_after, description = EXCLUDED.description,
        raw = EXCLUDED.raw, kv_ref = EXCLUDED.kv_ref, updated_at = now() AT TIME ZONE 'UTC'
    WHERE (t.account_id, t.op_type, t.at, t.day, t.amount, t.currency, t.balance_after,
           t.description, t.raw, t.kv_ref)
          IS DISTINCT FROM (EXCLUDED.account_id, EXCLUDED.op_type, EXCLUDED.at, EXCLUDED.day,
           EXCLUDED.amount, EXCLUDED.currency, EXCLUDED.balance_after, EXCLUDED.description,
           EXCLUDED.raw, EXCLUDED.kv_ref)
$$;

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

CREATE OR REPLACE FUNCTION fin_mirror_bybit(doc_id text, body jsonb) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    ref text := 'finance_bybit/' || doc_id;
    v_account bigint;
    item jsonb;
    moment timestamptz;
    stamp text;
    refusal jsonb;
    kept text[] := '{}';
BEGIN
    IF position('/' in doc_id) = 0 THEN
        PERFORM fin_account_upsert('bybit', 'Bybit', 'USD', NULL, 'exchange', 'bybit:' || doc_id);
        -- Код отказа ручки карты приходит в отчёте синхронизации: refusals[путь]; текст — в журнале службы.
        SELECT r.value INTO refusal FROM jsonb_each(fin_object(body->'refusals')) r
        WHERE r.key LIKE '/v5/card/%' LIMIT 1;
        INSERT INTO fin_sync_state AS s (source, scope, endpoint, kv, last_attempt_at, last_ok_at,
                                         ret_code, ret_msg)
        VALUES ('bybit', doc_id, 'card', body, fin_tstz(body->>'last_sync') AT TIME ZONE 'UTC',
                CASE WHEN refusal IS NULL AND jsonb_array_length(fin_array(body->'errors')) = 0
                     THEN fin_tstz(body->>'last_sync') AT TIME ZONE 'UTC' END,
                fin_num(refusal)::bigint, NULL)
        ON CONFLICT (source, scope, endpoint) DO UPDATE SET
            kv = EXCLUDED.kv, last_attempt_at = EXCLUDED.last_attempt_at,
            last_ok_at = coalesce(EXCLUDED.last_ok_at, s.last_ok_at),
            ret_code = EXCLUDED.ret_code, ret_msg = EXCLUDED.ret_msg,
            updated_at = now() AT TIME ZONE 'UTC';
        RETURN;
    END IF;
    v_account := fin_account_upsert('bybit', 'Bybit', 'USD', NULL, 'exchange',
                                     'bybit:' || split_part(doc_id, '/', 1));
    FOR item IN SELECT value FROM jsonb_each(fin_object(body->'items')) LOOP
        CONTINUE WHEN fin_num(item->'amount') IS NULL OR fin_date(item->>'day') IS NULL
                   OR coalesce(item->>'proof', '') = '';
        stamp := substring(item->>'preview' from '[0-9]{2}\.[0-9]{2}\.[0-9]{4} [0-9]{2}:[0-9]{2}');
        moment := CASE WHEN stamp IS NULL THEN fin_date(item->>'day')::timestamp AT TIME ZONE 'Asia/Bangkok'
                       ELSE to_timestamp(stamp, 'DD.MM.YYYY HH24:MI')::timestamp AT TIME ZONE 'Asia/Bangkok' END;
        PERFORM fin_tx_upsert(v_account, 'bybit-card:' || (item->>'proof'), 'card', moment,
            fin_date(item->>'day'),
            CASE WHEN item->>'kind' = 'refund' THEN 1 ELSE -1 END * abs(fin_num(item->'amount')),
            upper(item->>'currency'), NULL, item->>'title', item, ref);
        kept := kept || ('bybit-card:' || (item->>'proof'));
    END LOOP;
    DELETE FROM fin_transactions WHERE kv_ref = ref AND NOT external_hash = ANY(kept);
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

CREATE OR REPLACE FUNCTION fin_mirror_record(doc_id text, body jsonb) RETURNS void
LANGUAGE sql AS $$
    INSERT INTO fin_records AS r (id, rev, kind, day, amount, currency, title, category, account, target,
                                  target_amount, target_currency, settled, archived, payer,
                                  account_owner, repeat, payments, source, kv)
    VALUES (doc_id, CASE WHEN jsonb_typeof(body->'rev') = 'number' THEN (body->>'rev')::numeric::int END,
            body->>'kind', fin_date(body->>'day'), fin_num(body->'amount'), body->>'currency',
            body->>'title', body->>'category', body->>'account', body->>'target',
            fin_num(body->'target_amount'), body->>'target_currency', fin_date(body->>'settled'),
            CASE WHEN jsonb_typeof(body->'archived') = 'boolean' THEN (body->>'archived')::boolean END,
            body->>'payer', body->>'account_owner', body->>'repeat',
            CASE WHEN jsonb_typeof(body->'payments') = 'object' THEN body->'payments' END,
            body->>'source', body)
    ON CONFLICT (id) DO UPDATE SET
        rev = EXCLUDED.rev, kind = EXCLUDED.kind, day = EXCLUDED.day, amount = EXCLUDED.amount,
        currency = EXCLUDED.currency, title = EXCLUDED.title, category = EXCLUDED.category,
        account = EXCLUDED.account, target = EXCLUDED.target, target_amount = EXCLUDED.target_amount,
        target_currency = EXCLUDED.target_currency, settled = EXCLUDED.settled,
        archived = EXCLUDED.archived, payer = EXCLUDED.payer, account_owner = EXCLUDED.account_owner,
        repeat = EXCLUDED.repeat, payments = EXCLUDED.payments, source = EXCLUDED.source,
        kv = EXCLUDED.kv, updated_at = now() AT TIME ZONE 'UTC'
$$;

CREATE OR REPLACE FUNCTION fin_mirror_upsert(doc_kind text, doc_id text, body jsonb) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    CASE doc_kind
        WHEN 'finance' THEN PERFORM fin_mirror_record(doc_id, body);
        WHEN 'finance_balances' THEN PERFORM fin_mirror_balances(doc_id, body);
        WHEN 'finance_mono' THEN PERFORM fin_mirror_mono(doc_id, body);
        WHEN 'finance_mono_month' THEN PERFORM fin_mirror_mono_month(doc_id, body);
        WHEN 'finance_bybit' THEN PERFORM fin_mirror_bybit(doc_id, body);
        ELSE NULL;
    END CASE;
END $$;

-- Удалённый документ уносит свои строки; счета и состояние синхронизации остаются.
CREATE OR REPLACE FUNCTION fin_mirror_forget(doc_kind text, doc_id text) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    CASE doc_kind
        WHEN 'finance' THEN DELETE FROM fin_records WHERE id = doc_id;
        WHEN 'finance_balances' THEN DELETE FROM fin_balances WHERE kv_ref = doc_id;
        WHEN 'finance_mono_month', 'finance_bybit' THEN
            DELETE FROM fin_transactions WHERE kv_ref = doc_kind || '/' || doc_id;
        ELSE NULL;
    END CASE;
END $$;

CREATE OR REPLACE FUNCTION fin_mirror() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    BEGIN
        IF TG_OP IN ('UPDATE', 'DELETE') AND (TG_OP = 'DELETE' OR OLD.kind <> NEW.kind OR OLD.id <> NEW.id) THEN
            PERFORM fin_mirror_forget(OLD.kind, OLD.id);
        END IF;
        IF TG_OP IN ('INSERT', 'UPDATE') THEN
            PERFORM fin_mirror_upsert(NEW.kind, NEW.id, NEW.body);
        END IF;
    EXCEPTION WHEN others THEN
        RAISE WARNING 'fin_mirror %: % (%)', TG_OP, SQLERRM, SQLSTATE;
    END;
    RETURN NULL;
END $$;

CREATE OR REPLACE TRIGGER fin_mirror_ins
AFTER INSERT ON console_studio_items
FOR EACH ROW WHEN (NEW.kind IN ('finance', 'finance_balances', 'finance_mono', 'finance_mono_month', 'finance_bybit'))
EXECUTE FUNCTION fin_mirror();
CREATE OR REPLACE TRIGGER fin_mirror_upd
AFTER UPDATE ON console_studio_items
FOR EACH ROW WHEN (OLD.kind IN ('finance', 'finance_balances', 'finance_mono', 'finance_mono_month', 'finance_bybit')
                OR NEW.kind IN ('finance', 'finance_balances', 'finance_mono', 'finance_mono_month', 'finance_bybit'))
EXECUTE FUNCTION fin_mirror();
CREATE OR REPLACE TRIGGER fin_mirror_del
AFTER DELETE ON console_studio_items
FOR EACH ROW WHEN (OLD.kind IN ('finance', 'finance_balances', 'finance_mono', 'finance_mono_month', 'finance_bybit'))
EXECUTE FUNCTION fin_mirror();

-- Переписывает копию из KV: счета и Mono первыми (имена счетов для выписок),
-- затем остальное; строки удалённых документов очищаются. Возвращает число документов.
CREATE OR REPLACE FUNCTION finance_resync() RETURNS bigint
LANGUAGE plpgsql AS $$
DECLARE
    done bigint := 0;
    doc record;
BEGIN
    FOR doc IN
        SELECT kind, id, body FROM console_studio_items
        WHERE kind IN ('finance', 'finance_balances', 'finance_mono', 'finance_mono_month', 'finance_bybit')
        ORDER BY CASE kind WHEN 'finance_mono' THEN 0 WHEN 'finance_bybit' THEN 1 ELSE 2 END,
                 position('/' in id), kind, id
    LOOP
        PERFORM fin_mirror_upsert(doc.kind, doc.id, doc.body);
        done := done + 1;
    END LOOP;
    DELETE FROM fin_records r WHERE NOT EXISTS (
        SELECT 1 FROM console_studio_items k WHERE k.kind = 'finance' AND k.id = r.id);
    DELETE FROM fin_balances b WHERE b.kv_ref IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM console_studio_items k WHERE k.kind = 'finance_balances' AND k.id = b.kv_ref);
    DELETE FROM fin_transactions t WHERE t.kv_ref IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM console_studio_items k
        WHERE k.kind = split_part(t.kv_ref, '/', 1)
          AND k.id = substr(t.kv_ref, length(split_part(t.kv_ref, '/', 1)) + 2));
    RETURN done;
END $$;

-- Сверка KV и таблиц. Числа: остатки, операции Mono и карты Bybit, записи.
-- «…_days_differ» — число (валюта, день), где сумма или число остатков разошлись.
-- «…_rows_differ» — строки, которые есть только с одной стороны при сравнении
-- ключей, значений и связи со счётом (ключ счёта); должно быть 0.
CREATE OR REPLACE FUNCTION finance_parity()
RETURNS TABLE (check_name text, kv numeric, tables numeric)
LANGUAGE sql STABLE AS $$
    WITH kv_points AS (
        SELECT k.id AS currency, fin_date(p->>'day') AS day, fin_num(p->'balance') AS amount,
               fin_point_source(p) AS source, coalesce((p->>'estimated')::boolean, false) AS estimated,
               fin_tstz(p->>'observed_at') AS observed_at,
               coalesce(fin_point_ref(k.id, p), fin_account_key(k.id, p->>'account')) AS account
        FROM console_studio_items k, jsonb_array_elements(fin_array(k.body->'snapshots')) p
        WHERE k.kind = 'finance_balances' AND fin_date(p->>'day') IS NOT NULL
          AND coalesce(p->>'account', '') <> ''
    ), tb_points AS (
        SELECT b.kv_ref AS currency, b.day, b.amount, b.source, b.estimated, b.observed_at,
               a.external_hash AS account
        FROM fin_balances b JOIN fin_accounts a ON a.id = b.account_id WHERE b.kv_ref IS NOT NULL
    ), kv_days AS (
        SELECT currency, day, count(*) AS n, sum(amount) AS total FROM kv_points GROUP BY 1, 2
    ), tb_days AS (
        SELECT currency, day, count(*) AS n, sum(amount) AS total FROM tb_points GROUP BY 1, 2
    ), mono AS (
        SELECT count(*) AS n FROM console_studio_items k, jsonb_each(fin_object(k.body->'items')) i
        WHERE k.kind = 'finance_mono_month'
    ), kv_mono AS (
        SELECT 'finance_mono_month/' || k.id AS ref, 'mono:' || i.key AS hash,
               'mono:' || split_part(k.id, ':', 1) AS account, to_timestamp(fin_num(i.value->'at')) AS at,
               fin_date(i.value->>'day') AS day, fin_num(i.value->'amount') AS amount,
               fin_num(i.value->'balance') AS balance
        FROM console_studio_items k, jsonb_each(fin_object(k.body->'items')) i
        WHERE k.kind = 'finance_mono_month' AND fin_num(i.value->'amount') IS NOT NULL
          AND fin_num(i.value->'at') IS NOT NULL AND fin_date(i.value->>'day') IS NOT NULL
    ), tb_mono AS (
        SELECT t.kv_ref, t.external_hash, a.external_hash, t.at, t.day, t.amount, t.balance_after
        FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id
        WHERE t.kv_ref LIKE 'finance\_mono\_month/%'
    ), card AS (
        SELECT count(DISTINCT i.value->>'proof') AS n
        FROM console_studio_items k, jsonb_each(fin_object(k.body->'items')) i
        WHERE k.kind = 'finance_bybit' AND position('/' in k.id) > 0
    ), kv_card AS (
        SELECT DISTINCT 'bybit-card:' || (i.value->>'proof') AS hash,
               'bybit:' || split_part(k.id, '/', 1) AS account, fin_date(i.value->>'day') AS day,
               CASE WHEN i.value->>'kind' = 'refund' THEN 1 ELSE -1 END * abs(fin_num(i.value->'amount')) AS amount,
               upper(i.value->>'currency') AS currency, i.value->>'title' AS title
        FROM console_studio_items k, jsonb_each(fin_object(k.body->'items')) i
        WHERE k.kind = 'finance_bybit' AND position('/' in k.id) > 0
          AND fin_num(i.value->'amount') IS NOT NULL AND fin_date(i.value->>'day') IS NOT NULL
          AND coalesce(i.value->>'proof', '') <> ''
    ), tb_card AS (
        SELECT t.external_hash, a.external_hash, t.day, t.amount, t.currency, t.description
        FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id
        WHERE t.kv_ref LIKE 'finance\_bybit/%'
    ), kv_records AS (
        SELECT id, body FROM console_studio_items WHERE kind = 'finance'
    ), tb_records AS (
        SELECT id, kv FROM fin_records
    )
    SELECT 'balances', (SELECT count(*) FROM kv_points), (SELECT count(*) FROM tb_points)
    UNION ALL
    SELECT 'balances_days_differ', 0,
           (SELECT count(*) FROM kv_days k FULL JOIN tb_days t USING (currency, day)
            WHERE k.n IS DISTINCT FROM t.n OR k.total IS DISTINCT FROM t.total)
    UNION ALL
    SELECT 'balances_rows_differ', 0,
           (SELECT count(*) FROM ((SELECT * FROM kv_points EXCEPT ALL SELECT * FROM tb_points)
                                  UNION ALL (SELECT * FROM tb_points EXCEPT ALL SELECT * FROM kv_points)) d)
    UNION ALL
    SELECT 'mono_operations', (SELECT n FROM mono), (SELECT count(*) FROM tb_mono)
    UNION ALL
    SELECT 'mono_rows_differ', 0,
           (SELECT count(*) FROM ((SELECT * FROM kv_mono EXCEPT ALL SELECT * FROM tb_mono)
                                  UNION ALL (SELECT * FROM tb_mono EXCEPT ALL SELECT * FROM kv_mono)) d)
    UNION ALL
    SELECT 'bybit_card_operations', (SELECT n FROM card), (SELECT count(*) FROM tb_card)
    UNION ALL
    SELECT 'bybit_card_rows_differ', 0,
           (SELECT count(*) FROM ((SELECT * FROM kv_card EXCEPT SELECT * FROM tb_card)
                                  UNION ALL (SELECT * FROM tb_card EXCEPT SELECT * FROM kv_card)) d)
    UNION ALL
    SELECT 'records', (SELECT count(*) FROM kv_records), (SELECT count(*) FROM tb_records)
    UNION ALL
    SELECT 'records_rows_differ', 0,
           (SELECT count(*) FROM ((SELECT * FROM kv_records EXCEPT ALL SELECT * FROM tb_records)
                                  UNION ALL (SELECT * FROM tb_records EXCEPT ALL SELECT * FROM kv_records)) d)
$$;

-- Перенос под той же транзакцией, что и включение триггеров: документ,
-- записанный между переносом и триггером, не теряется.
SELECT finance_resync();

DO $$
DECLARE
    bad text;
BEGIN
    SELECT string_agg(check_name || ' ' || kv || '/' || tables, ', ') INTO bad
    FROM finance_parity() WHERE kv IS DISTINCT FROM tables;
    IF bad IS NOT NULL THEN
        RAISE EXCEPTION 'finance: копия не совпала с KV (%)', bad;
    END IF;
    RAISE NOTICE 'finance: копия совпала с KV по остаткам, операциям и записям';
END $$;

COMMIT;
