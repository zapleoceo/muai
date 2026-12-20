-- 105 (Офис с нуля, D1): тень Сервер-диспетчера.
--   * dispatcher_shadow — одно решение на входящее (item_id = inbox_items.id): реакция, кто решил
--     (rule:<имя> | queue:<имя>@<версия>/<шаг>), замер SLA от received_at, шаги и попытки очереди.
--     Пишет только служба vera3-dispatcher в режиме DISPATCHER_MODE=shadow; повтор того же
--     входящего ничего не меняет (первичный ключ, ON CONFLICT DO NOTHING).
--     Текста сообщений нет: только summary/reason модели до 300 знаков, как в inbox_items.
--     Внешнего ключа на inbox_items нет намеренно: тень не берёт блокировок на чужих строках.
-- Только новая пустая таблица; старый код её не читает. Идемпотентна.
-- Применять ДО выкладки кода (scripts/apply_migration.sh), после бэкапа.

\set ON_ERROR_STOP on

BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS dispatcher_shadow (
    item_id       BIGINT       PRIMARY KEY,
    source_kind   VARCHAR(16)  NOT NULL,
    source_ref    VARCHAR(128) NOT NULL,
    received_at   TIMESTAMP    NOT NULL,
    decided_at    TIMESTAMP    NOT NULL,
    decision_ms   INTEGER      NOT NULL,
    sla_state     VARCHAR(16)  NOT NULL CONSTRAINT ck_dispatcher_shadow_sla
                                   CHECK (sla_state IN ('in_time', 'late', 'breach_model', 'breach_queue')),
    reaction      VARCHAR(24)  NOT NULL,
    decided_by    VARCHAR(128) NOT NULL,
    rules_version VARCHAR(64),
    summary       VARCHAR(300),
    reason        VARCHAR(300),
    proposal      JSONB        NOT NULL DEFAULT '{}'::jsonb,
    attempts      JSONB        NOT NULL DEFAULT '[]'::jsonb,
    steps         JSONB        NOT NULL DEFAULT '[]'::jsonb
);
CREATE INDEX IF NOT EXISTS ix_dispatcher_shadow_decided ON dispatcher_shadow (decided_at);

INSERT INTO schema_migrations (version, note)
VALUES ('105_dispatcher_shadow', 'dispatcher_shadow (D1, тень)')
ON CONFLICT (version) DO NOTHING;
COMMIT;

-- Остановка без отката схемы: DISPATCHER_MODE=off (или убрать профиль dispatcher).
-- Откат схемы: infra/rollback/105_dispatcher_shadow_down.sql — таблица уходит в
-- dispatcher_shadow_105_saved, строка 105 в schema_migrations удаляется, повторный накат чистый.
