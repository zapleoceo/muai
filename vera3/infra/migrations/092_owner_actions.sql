-- 092: журнал действий владельца и пометка уведомлений безопасности (Офис с нуля, T1 §4.1, часть D2).
--
-- 1) Создаёт таблицу owner_actions (Дуэт, Dot и пульт записывают, что владелец сделал в чужой
--    системе; письмо биржи получает подсказку «похоже на действие #N», но ничем не закрывается).
-- 2) ЗАМЕНЯЕТ рабочую функцию inbox_items_derive (её вызывают триггеры зеркала из 091 на каждую запись
--    документов Входящих): документ решения с объектом security даёт kind=security,
--    reaction=security_alert, а решение владельца (decided_by owner:…) повторная запись не откатывает.
--    Остальные ветки — слово в слово как в 091.
--
-- Порядок выката любой: без 092 код работает (пометка security лежит в документе, журнал недоступен,
-- ручки журнала отвечают 503); без кода 092 безвредна (таблица пустая, ветка security не срабатывает).
-- Данные не меняются, повтор безопасен. Откат: infra/rollback/092_owner_actions_down.sql (возвращает функцию из 091
-- и удаляет таблицу).
-- Накат: scripts/apply_migration.sh infra/migrations/092_owner_actions.sql

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS owner_actions (
    id            BIGSERIAL PRIMARY KEY,
    at            TIMESTAMP    NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),  -- когда владелец это сделал, UTC
    system        VARCHAR(64)  NOT NULL,           -- bybit, binance, okx
    account       VARCHAR(255) NOT NULL,
    action        VARCHAR(64)  NOT NULL,           -- api_settings_changed, login_new_device …
    params        JSONB        NOT NULL DEFAULT '{}'::jsonb,
    source        VARCHAR(32)  NOT NULL,           -- duet | dot | console | owner_retro
    recorded_by   VARCHAR(128),
    confirmed     BOOLEAN      NOT NULL DEFAULT TRUE,
    used_event_id BIGINT                           -- письмо, которому запись дала подсказку (одно на запись)
);

CREATE INDEX IF NOT EXISTS ix_owner_actions_match ON owner_actions (system, account, action, at DESC);

-- После отката (infra/rollback/092_owner_actions_down.sql) журнал лежит в owner_actions_092_saved.
-- Повторный накат возвращает записи с прежними id (закрытые владельцем уведомления остаются закрытыми),
-- освобождает сохранённую таблицу и продолжает нумерацию за максимальным id.
DO $$
DECLARE top bigint;
BEGIN
    IF to_regclass('public.owner_actions_092_saved') IS NOT NULL THEN
        INSERT INTO owner_actions (id, at, system, account, action, params, source, recorded_by,
                                   confirmed, used_event_id)
            SELECT id, at, system, account, action, params, source, recorded_by, confirmed, used_event_id
            FROM owner_actions_092_saved ON CONFLICT (id) DO NOTHING;
        DELETE FROM owner_actions_092_saved;
        SELECT GREATEST(COALESCE((SELECT max(id) FROM owner_actions), 0), 1) INTO top;
        PERFORM setval(pg_get_serial_sequence('owner_actions', 'id'), top);
    END IF;
END $$;

CREATE OR REPLACE FUNCTION inbox_items_derive(item_id bigint) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    r jsonb;
    j jsonb;
    dec text;
    legacy text;
    sec boolean;
    keep boolean;
BEGIN
    SELECT inbox_obj(kv_receipt), inbox_obj(kv_job) INTO r, j FROM inbox_items WHERE id = item_id;
    -- Письмо биржи, помеченное живым маршрутом (документ решения содержит объект security).
    sec := jsonb_typeof(r->'security') = 'object';
    -- Решение владельца «Это ожидаемо» (owner_actions.mark_expected) повторная запись документа не откатывает.
    SELECT owner_action_id IS NOT NULL AND decided_by LIKE 'owner:%' INTO keep FROM inbox_items WHERE id = item_id;
    keep := COALESCE(keep, false);
    dec := left(r->>'decision', 32);
    legacy := r->>'reaction';
    UPDATE inbox_items SET
        decision = dec,
        job_state = left(j->>'state', 16),
        reason = CASE WHEN keep THEN reason ELSE r->>'reason' END,
        task_id = left(COALESCE(r->>'task_id', j->>'task'), 128),
        decision_ms = inbox_int(COALESCE(r->>'decision_ms', j->>'decision_ms')),
        sla_state = CASE
            WHEN inbox_int(COALESCE(r->>'decision_ms', j->>'decision_ms')) IS NULL THEN NULL
            WHEN COALESCE(r->>'late', j->>'late') = 'true' THEN 'late'
            ELSE 'in_time' END,
        decided_at = CASE WHEN dec IS NOT NULL AND dec <> 'pending'
                          THEN inbox_ts(r->>'at') END,
        decided_by = CASE
            WHEN keep THEN decided_by
            WHEN r IS NULL THEN NULL
            WHEN r->>'fallback' IS NOT NULL THEN 'rule:fallback'
            WHEN r ? 'ci_key' THEN 'rule:ci'
            WHEN r ? 'fingerprint' THEN 'owner:studio'
            ELSE 'kv:receipt' END,
        kind = CASE
            WHEN source_kind <> 'event' THEN NULL
            WHEN sec THEN 'security'
            WHEN legacy = 'media' THEN 'media'
            WHEN legacy IN ('ci', 'notice', 'news') OR r ? 'ci_key' THEN 'notification'
            ELSE 'message' END,
        reaction = CASE
            WHEN keep THEN reaction
            WHEN sec AND dec IS NOT NULL THEN 'security_alert'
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

-- Письма, помеченные кодом до накатки 092, получают kind=security / reaction=security_alert.
SELECT inbox_items_derive(id) FROM inbox_items WHERE jsonb_typeof(kv_receipt->'security') = 'object';

COMMIT;
