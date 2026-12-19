-- 092: журнал действий владельца (Офис с нуля, T1 §4.1, часть D2).
--
-- Сюда пишут Дуэт, Dot и сам пульт, когда владелец что-то сделал в чужой
-- системе (сменил настройки API, вошёл с нового устройства…). Уведомление
-- безопасности, которое пришло после такой записи, закрывается как ожидаемое;
-- без записи — сразу показывается владельцу (vera_shared.inbox.owner_actions).
-- Совпадение только точное: система + аккаунт + действие + параметры, окно 30 мин.
--
-- Только добавляет; данные не меняются. Идемпотентна.
-- Накат: scripts/apply_migration.sh infra/migrations/092_owner_actions.sql

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS owner_actions (
    id          BIGSERIAL PRIMARY KEY,
    at          TIMESTAMP    NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),  -- когда владелец это сделал, UTC
    system      VARCHAR(64)  NOT NULL,           -- bybit, github, google …
    account     VARCHAR(255) NOT NULL,
    action      VARCHAR(64)  NOT NULL,           -- api_settings_changed, login_new_device …
    params      JSONB        NOT NULL DEFAULT '{}'::jsonb,
    source      VARCHAR(32)  NOT NULL,           -- duet | dot | console | owner_retro
    recorded_by VARCHAR(128),
    confirmed   BOOLEAN      NOT NULL DEFAULT TRUE
);

CREATE INDEX IF NOT EXISTS ix_owner_actions_match ON owner_actions (system, account, action, at DESC);

-- Живой маршрут Входящих кладёт в документ решения реакцию expected | security_alert и
-- owner_action_id; копия в inbox_items (091) получает из них kind=security, reaction и
-- owner_action_id. Остальные ветки — как в 091.
CREATE OR REPLACE FUNCTION inbox_items_derive(item_id bigint) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    r jsonb;
    j jsonb;
    dec text;
    legacy text;
    keep boolean;
BEGIN
    SELECT inbox_obj(kv_receipt), inbox_obj(kv_job) INTO r, j FROM inbox_items WHERE id = item_id;
    -- Решение владельца «Это ожидаемо» (owner_actions.mark_expected) документ KV не перетирает.
    SELECT owner_action_id IS NOT NULL AND decided_by LIKE 'owner:%' INTO keep FROM inbox_items WHERE id = item_id;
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
            WHEN legacy IN ('expected', 'security_alert') THEN 'rule:owner_actions'
            WHEN r->>'fallback' IS NOT NULL THEN 'rule:fallback'
            WHEN r ? 'ci_key' THEN 'rule:ci'
            WHEN r ? 'fingerprint' THEN 'owner:studio'
            ELSE 'kv:receipt' END,
        kind = CASE
            WHEN source_kind <> 'event' THEN NULL
            WHEN legacy IN ('expected', 'security_alert') THEN 'security'
            WHEN legacy = 'media' THEN 'media'
            WHEN legacy IN ('ci', 'notice', 'news') OR r ? 'ci_key' THEN 'notification'
            ELSE 'message' END,
        reaction = CASE
            WHEN keep THEN reaction
            WHEN dec IS NULL OR dec = 'pending' THEN NULL
            WHEN legacy IN ('expected', 'security_alert') THEN legacy
            WHEN legacy = 'reply' THEN 'reply_needed'
            WHEN legacy IN ('finance', 'payment_notice') THEN 'to_finance'
            WHEN dec = 'action' THEN 'assign'
            ELSE 'no_action' END,
        owner_action_id = CASE WHEN keep THEN owner_action_id
                               WHEN legacy IN ('expected', 'security_alert') THEN inbox_int(r->>'owner_action_id')
                               ELSE owner_action_id END,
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

COMMIT;
