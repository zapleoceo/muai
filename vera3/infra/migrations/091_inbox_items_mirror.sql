-- 091: двойная запись Входящих (T1 §4.1, §10, часть I1).
--
-- Документы inbox_job / inbox_receipt пишут семь мест (rapid, dispatch,
-- studio_tasks, pending_ci, разбор почты CI в vera_shared, SQL-триггер 087 и
-- аренды jobs.*). Зеркалим их триггером, а не правкой каждого места: копия в
-- inbox_items пишется в той же транзакции, что и документ, и новый писатель
-- KV не может её обойти. Снимается вместе со старым путём записи.
--
-- Затем идемпотентный перенос уже накопленных документов и сверка счётчиков:
-- миграция падает, если число документов KV и строк-копий не совпало.
--
-- Только добавляет; console_studio_items не меняется.
-- Накат после 090: scripts/apply_migration.sh infra/migrations/091_inbox_items_mirror.sql

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE OR REPLACE FUNCTION inbox_ts(raw text) RETURNS timestamp
LANGUAGE plpgsql STABLE AS $$
BEGIN
    RETURN raw::timestamptz AT TIME ZONE 'UTC';
EXCEPTION WHEN others THEN
    RETURN NULL;
END $$;

-- Производные колонки считаются из обоих документов сразу: решение важнее
-- состояния задания, а задание без решения показывает, где разбор сейчас.
CREATE OR REPLACE FUNCTION inbox_items_derive(item_id bigint) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    r jsonb;
    j jsonb;
    dec text;
    legacy text;
BEGIN
    SELECT kv_receipt, kv_job INTO r, j FROM inbox_items WHERE id = item_id;
    dec := r->>'decision';
    legacy := r->>'reaction';
    UPDATE inbox_items SET
        decision = dec,
        job_state = j->>'state',
        reason = r->>'reason',
        task_id = COALESCE(r->>'task_id', j->>'task'),
        decision_ms = COALESCE(r->>'decision_ms', j->>'decision_ms')::numeric::int,
        sla_state = CASE
            WHEN COALESCE(r->>'decision_ms', j->>'decision_ms') IS NULL THEN NULL
            WHEN COALESCE(r->>'late', j->>'late') = 'true' THEN 'late'
            ELSE 'in_time' END,
        decided_at = CASE WHEN dec IS NOT NULL AND dec <> 'pending'
                          THEN inbox_ts(r->>'at') END,
        decided_by = CASE
            WHEN r IS NULL THEN NULL
            WHEN r->>'fallback' IS NOT NULL THEN 'rule:fallback'
            WHEN r ? 'ci_key' THEN 'rule:ci'
            WHEN r ? 'fingerprint' THEN 'owner:studio'
            ELSE 'kv:receipt' END,
        kind = CASE
            WHEN source_kind <> 'event' THEN NULL
            WHEN legacy = 'media' THEN 'media'
            WHEN legacy IN ('ci', 'notice', 'news') OR r ? 'ci_key' THEN 'notification'
            ELSE 'message' END,
        reaction = CASE
            WHEN dec IS NULL OR dec = 'pending' THEN NULL
            WHEN legacy = 'reply' THEN 'reply_needed'
            WHEN legacy IN ('finance', 'payment_notice') THEN 'to_finance'
            WHEN dec = 'action' THEN 'assign'
            ELSE 'no_action' END,
        status = CASE
            WHEN dec = 'pending' THEN 'deciding'
            WHEN dec IS NOT NULL THEN 'decided'
            WHEN j->>'state' = 'excluded' THEN 'closed'
            WHEN j->>'state' IN ('decided', 'existing') THEN 'decided'
            WHEN j->>'state' IN ('specialist', 'fallback') THEN 'deciding'
            WHEN j ? 'fence' THEN 'deciding'
            ELSE 'new' END,
        updated_at = now() AT TIME ZONE 'UTC'
    WHERE id = item_id;
END $$;

CREATE OR REPLACE FUNCTION inbox_items_upsert(doc_kind text, doc_id text, body jsonb) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    ref_kind text := CASE WHEN doc_id ~ '^[0-9]{1,18}$' THEN 'event' ELSE 'system' END;
    ev_source text;
    ev_account text;
    ev_received timestamp;
    ev_occurred timestamp;
    item_id bigint;
BEGIN
    IF ref_kind = 'event' THEN
        SELECT e.source, e.account, e.received_at, e.occurred_at
          INTO ev_source, ev_account, ev_received, ev_occurred
          FROM events e WHERE e.id = doc_id::bigint;
    END IF;
    INSERT INTO inbox_items AS i (source_kind, source_ref, source, account, received_at, occurred_at,
                                  kv_receipt, kv_job)
    VALUES (ref_kind, doc_id, ev_source, ev_account, ev_received, ev_occurred,
            CASE WHEN doc_kind = 'inbox_receipt' THEN body END,
            CASE WHEN doc_kind = 'inbox_job' THEN body - 'due' END)
    ON CONFLICT (source_kind, source_ref) DO UPDATE SET
        kv_receipt = CASE WHEN doc_kind = 'inbox_receipt' THEN EXCLUDED.kv_receipt ELSE i.kv_receipt END,
        kv_job = CASE WHEN doc_kind = 'inbox_job' THEN EXCLUDED.kv_job ELSE i.kv_job END,
        source = COALESCE(i.source, EXCLUDED.source),
        account = COALESCE(i.account, EXCLUDED.account),
        received_at = COALESCE(i.received_at, EXCLUDED.received_at),
        occurred_at = COALESCE(i.occurred_at, EXCLUDED.occurred_at)
    RETURNING id INTO item_id;
    PERFORM inbox_items_derive(item_id);
END $$;

CREATE OR REPLACE FUNCTION inbox_items_mirror() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM inbox_items_upsert(NEW.kind, NEW.id, NEW.body);
    RETURN NEW;
END $$;

CREATE OR REPLACE TRIGGER inbox_items_mirror
AFTER INSERT OR UPDATE ON console_studio_items
FOR EACH ROW WHEN (NEW.kind IN ('inbox_receipt', 'inbox_job'))
EXECUTE FUNCTION inbox_items_mirror();

-- Перенос под той же транзакцией, что и включение триггера: документ,
-- записанный между переносом и триггером, не теряется.
SELECT inbox_items_upsert(kind, id, body) FROM console_studio_items
WHERE kind IN ('inbox_receipt', 'inbox_job') ORDER BY kind, id;

DO $$
DECLARE
    kv_r bigint; kv_j bigint; t_r bigint; t_j bigint;
BEGIN
    SELECT count(*) FILTER (WHERE kind = 'inbox_receipt'), count(*) FILTER (WHERE kind = 'inbox_job')
      INTO kv_r, kv_j FROM console_studio_items WHERE kind IN ('inbox_receipt', 'inbox_job');
    SELECT count(kv_receipt), count(kv_job) INTO t_r, t_j FROM inbox_items;
    IF kv_r <> t_r OR kv_j <> t_j THEN
        RAISE EXCEPTION 'inbox_items: счётчики не совпали (receipt % / %, job % / %)', kv_r, t_r, kv_j, t_j;
    END IF;
    RAISE NOTICE 'inbox_items: receipt %, job %', t_r, t_j;
END $$;

COMMIT;
