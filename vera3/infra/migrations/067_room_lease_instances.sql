-- 067 (Офис v2 E0): изоляция аренды по экземплярам — principal × instance × epoch.
--   * room_lease_instances — экземпляры держателей: сервер выдаёт instance_id и секрет
--     эпохи (хранится только sha256); reconnect (resume) повышает epoch.
--   * room_tasks.holder_instance / holder_epoch — кто именно держит аренду. NULL — аренда
--     старого клиента без instance (режим legacy), поведение которого не меняется.
-- Только добавляет: колонки без DEFAULT (NULL) и новая пустая таблица — без перезаписи
-- room_tasks. Данные не удаляются и не меняются. Идемпотентна (повторный накат безопасен).
-- Применять ДО выкладки кода, который их читает (scripts/apply_migration.sh), после бэкапа.

\set ON_ERROR_STOP on

BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS room_lease_instances (
    instance_id   VARCHAR(64)  PRIMARY KEY,
    principal     VARCHAR(64)  NOT NULL,
    epoch         BIGINT       NOT NULL DEFAULT 1,
    secret_sha256 VARCHAR(64)  NOT NULL,
    label         VARCHAR(128),
    client_info   JSONB        NOT NULL DEFAULT '{}'::jsonb,
    created_at    TIMESTAMP    NOT NULL DEFAULT now(),
    last_seen_at  TIMESTAMP    NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_room_lease_instances_principal
    ON room_lease_instances (principal, last_seen_at);

ALTER TABLE room_tasks ADD COLUMN IF NOT EXISTS holder_instance VARCHAR(64);
ALTER TABLE room_tasks ADD COLUMN IF NOT EXISTS holder_epoch BIGINT;

INSERT INTO schema_migrations (version, note)
VALUES ('067_room_lease_instances',
        'room_lease_instances, room_tasks.holder_instance/holder_epoch')
ON CONFLICT (version) DO NOTHING;
COMMIT;

-- Rollback: ничего не удаляется. Откат = redeploy предыдущего кода: он не читает новые
-- колонки и таблицу, аренды с holder_instance для него выглядят как обычные аренды
-- principal. DROP — только отдельным решением владельца.
