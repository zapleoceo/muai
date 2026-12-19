-- 092 (откат): вернуть inbox_items_derive из 091 и удалить журнал действий владельца.
-- Журнал сохраняется в owner_actions_092_saved (удалять отдельно, когда он не нужен).
-- Строки inbox_items не трогаются; их kind/reaction пересчитаются при следующей записи документа.
-- Накат: docker exec -i vera3-postgres psql -U vera -d vera -v ON_ERROR_STOP=1 < infra/rollback/092_owner_actions_down.sql
-- Затем: DELETE FROM schema_migrations WHERE version = '092_owner_actions';

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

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

-- Записи журнала (в том числе решения владельца «Это ожидаемо») не теряем: таблица уходит в
-- owner_actions_092_saved. Повторный откат дописывает в неё остаток и убирает рабочую таблицу.
DO $$
BEGIN
    IF to_regclass('public.owner_actions') IS NOT NULL THEN
        IF to_regclass('public.owner_actions_092_saved') IS NULL THEN
            ALTER TABLE owner_actions RENAME TO owner_actions_092_saved;
            ALTER INDEX IF EXISTS ix_owner_actions_match RENAME TO ix_owner_actions_092_saved;
        ELSE
            -- Нумерация сохранённой таблицы (старая последовательность) уходит за максимум обеих таблиц.
            PERFORM setval(pg_get_serial_sequence('owner_actions_092_saved', 'id'),
                           GREATEST((SELECT max(id) FROM owner_actions_092_saved),
                                    (SELECT max(id) FROM owner_actions), 1));
            -- Строка, чей id уже занят в сохранённой таблице, получает новый id: живая запись не теряется.
            INSERT INTO owner_actions_092_saved (at, system, account, action, params, source,
                                                 recorded_by, confirmed, used_event_id)
                SELECT at, system, account, action, params, source, recorded_by, confirmed, used_event_id
                FROM owner_actions WHERE id IN (SELECT id FROM owner_actions_092_saved);
            -- Остальные строки переносятся с прежними id.
            INSERT INTO owner_actions_092_saved (id, at, system, account, action, params, source,
                                                 recorded_by, confirmed, used_event_id)
                SELECT id, at, system, account, action, params, source, recorded_by, confirmed, used_event_id
                FROM owner_actions WHERE id NOT IN (SELECT id FROM owner_actions_092_saved);
            DROP TABLE owner_actions;
        END IF;
    END IF;
END $$;

COMMIT;
