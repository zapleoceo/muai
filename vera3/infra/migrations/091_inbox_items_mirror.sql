-- 091: двойная запись Входящих (T1 §4.1, §10, часть I1).
--
-- Документы inbox_job / inbox_receipt пишут семь мест (rapid, dispatch,
-- studio_tasks, pending_ci, разбор почты CI в vera_shared, SQL-триггер 087 и
-- аренды jobs.*). Зеркалим их триггером, а не правкой каждого места: копия в
-- inbox_items пишется в той же транзакции, что и документ, и новый писатель
-- KV не может её обойти. Удаление документа и смена его kind/id тоже
-- зеркалятся: старая копия очищается, производные колонки пересчитываются.
--
-- Сбой зеркала не откатывает запись KV: старые документы бывают любой формы,
-- поэтому разбор значений безопасный, а любая ошибка копии — WARNING в журнал
-- Postgres. Пропущенную копию находит сверка содержимого (repo.parity) и
-- чинит повторный вызов inbox_items_resync().
--
-- Затем идемпотентный перенос накопленных документов и сверка: миграция
-- падает, если ключи или содержимое KV и копий не совпали.
--
-- Откат (вернуть только KV, данные не трогать):
--   DROP TRIGGER IF EXISTS inbox_items_mirror_ins ON console_studio_items;
--   DROP TRIGGER IF EXISTS inbox_items_mirror_upd ON console_studio_items;
--   DROP TRIGGER IF EXISTS inbox_items_mirror_del ON console_studio_items;
-- и INBOX_STORE=kv. Повторное включение — накат этого файла заново.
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

CREATE OR REPLACE FUNCTION inbox_int(raw text) RETURNS integer
LANGUAGE plpgsql IMMUTABLE AS $$
BEGIN
    RETURN round(raw::numeric)::integer;
EXCEPTION WHEN others THEN
    RETURN NULL;
END $$;

-- Только объект JSON: строка или массив в старом документе — это «нет полей».
CREATE OR REPLACE FUNCTION inbox_obj(doc jsonb) RETURNS jsonb
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN jsonb_typeof(doc) = 'object' THEN doc END
$$;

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
    SELECT inbox_obj(kv_receipt), inbox_obj(kv_job) INTO r, j FROM inbox_items WHERE id = item_id;
    dec := left(r->>'decision', 32);
    legacy := r->>'reaction';
    UPDATE inbox_items SET
        decision = dec,
        job_state = left(j->>'state', 16),
        reason = r->>'reason',
        task_id = left(COALESCE(r->>'task_id', j->>'task'), 128),
        decision_ms = inbox_int(COALESCE(r->>'decision_ms', j->>'decision_ms')),
        sla_state = CASE
            WHEN inbox_int(COALESCE(r->>'decision_ms', j->>'decision_ms')) IS NULL THEN NULL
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
            WHEN j IS NULL AND r IS NULL AND status <> 'new' THEN status
            ELSE 'new' END,
        updated_at = clock_timestamp() AT TIME ZONE 'UTC'
    WHERE id = item_id;
END $$;

CREATE OR REPLACE FUNCTION inbox_ref_kind(doc_id text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN doc_id ~ '^[0-9]{1,18}$' THEN 'event' ELSE 'system' END
$$;

CREATE OR REPLACE FUNCTION inbox_items_upsert(doc_kind text, doc_id text, body jsonb) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    ref_kind text := inbox_ref_kind(doc_id);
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

-- Строка остаётся: у неё могут быть шаги и попытки нового диспетчера.
CREATE OR REPLACE FUNCTION inbox_items_forget(doc_kind text, doc_id text) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    item_id bigint;
BEGIN
    UPDATE inbox_items SET
        kv_receipt = CASE WHEN doc_kind = 'inbox_receipt' THEN NULL ELSE kv_receipt END,
        kv_job = CASE WHEN doc_kind = 'inbox_job' THEN NULL ELSE kv_job END
    WHERE source_kind = inbox_ref_kind(doc_id) AND source_ref = doc_id
    RETURNING id INTO item_id;
    IF item_id IS NOT NULL THEN
        PERFORM inbox_items_derive(item_id);
    END IF;
END $$;

CREATE OR REPLACE FUNCTION inbox_items_mirror() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    BEGIN
        IF TG_OP IN ('UPDATE', 'DELETE') AND OLD.kind IN ('inbox_receipt', 'inbox_job')
           AND (TG_OP = 'DELETE' OR OLD.kind <> NEW.kind OR OLD.id <> NEW.id) THEN
            PERFORM inbox_items_forget(OLD.kind, OLD.id);
        END IF;
        IF TG_OP IN ('INSERT', 'UPDATE') AND NEW.kind IN ('inbox_receipt', 'inbox_job') THEN
            PERFORM inbox_items_upsert(NEW.kind, NEW.id, NEW.body);
        END IF;
    EXCEPTION WHEN others THEN
        RAISE WARNING 'inbox_items_mirror %: % (%)', TG_OP, SQLERRM, SQLSTATE;
    END;
    RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS inbox_items_mirror ON console_studio_items;
CREATE OR REPLACE TRIGGER inbox_items_mirror_ins
AFTER INSERT ON console_studio_items
FOR EACH ROW WHEN (NEW.kind IN ('inbox_receipt', 'inbox_job'))
EXECUTE FUNCTION inbox_items_mirror();
CREATE OR REPLACE TRIGGER inbox_items_mirror_upd
AFTER UPDATE ON console_studio_items
FOR EACH ROW WHEN (OLD.kind IN ('inbox_receipt', 'inbox_job') OR NEW.kind IN ('inbox_receipt', 'inbox_job'))
EXECUTE FUNCTION inbox_items_mirror();
CREATE OR REPLACE TRIGGER inbox_items_mirror_del
AFTER DELETE ON console_studio_items
FOR EACH ROW WHEN (OLD.kind IN ('inbox_receipt', 'inbox_job'))
EXECUTE FUNCTION inbox_items_mirror();

-- Приводит копии к KV: недостающие и разошедшиеся пишет заново, лишние очищает.
-- Возвращает число исправленных документов; 0 — копия точная.
CREATE OR REPLACE FUNCTION inbox_items_resync() RETURNS bigint
LANGUAGE plpgsql AS $$
DECLARE
    fixed bigint := 0;
    doc record;
BEGIN
    FOR doc IN
        SELECT k.kind, k.id, k.body FROM console_studio_items k
        LEFT JOIN inbox_items i ON i.source_kind = inbox_ref_kind(k.id) AND i.source_ref = k.id
        WHERE (k.kind = 'inbox_receipt' AND i.kv_receipt IS DISTINCT FROM k.body)
           OR (k.kind = 'inbox_job' AND i.kv_job IS DISTINCT FROM k.body - 'due')
    LOOP
        PERFORM inbox_items_upsert(doc.kind, doc.id, doc.body);
        fixed := fixed + 1;
    END LOOP;
    FOR doc IN
        SELECT kinds.kind, i.source_ref AS id FROM inbox_items i
        CROSS JOIN (VALUES ('inbox_receipt'), ('inbox_job')) AS kinds(kind)
        WHERE ((kinds.kind = 'inbox_receipt' AND i.kv_receipt IS NOT NULL)
            OR (kinds.kind = 'inbox_job' AND i.kv_job IS NOT NULL))
          AND NOT EXISTS (SELECT 1 FROM console_studio_items k
                          WHERE k.kind = kinds.kind AND k.id = i.source_ref
                            AND inbox_ref_kind(k.id) = i.source_kind)
    LOOP
        PERFORM inbox_items_forget(doc.kind, doc.id);
        fixed := fixed + 1;
    END LOOP;
    RETURN fixed;
END $$;

-- Перенос под той же транзакцией, что и включение триггеров: документ,
-- записанный между переносом и триггером, не теряется.
SELECT inbox_items_resync();

DO $$
DECLARE
    missing bigint;
    extra bigint;
BEGIN
    SELECT count(*) INTO missing FROM console_studio_items k
    LEFT JOIN inbox_items i ON i.source_kind = inbox_ref_kind(k.id) AND i.source_ref = k.id
    WHERE (k.kind = 'inbox_receipt' AND i.kv_receipt IS DISTINCT FROM k.body)
       OR (k.kind = 'inbox_job' AND i.kv_job IS DISTINCT FROM k.body - 'due');
    SELECT (SELECT count(kv_receipt) + count(kv_job) FROM inbox_items)
         - (SELECT count(*) FROM console_studio_items WHERE kind IN ('inbox_receipt', 'inbox_job'))
      INTO extra;
    IF missing <> 0 OR extra <> 0 THEN
        RAISE EXCEPTION 'inbox_items: копия не совпала с KV (разошлось %, лишних %)', missing, extra;
    END IF;
    RAISE NOTICE 'inbox_items: копия совпала с KV по ключам и содержимому';
END $$;

COMMIT;
