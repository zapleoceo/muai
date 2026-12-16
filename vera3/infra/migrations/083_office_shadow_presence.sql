-- 083 (Офис v2): вторая выборка тени — по присутствию в комнате.
--   office_dispatch_shadow (registry, как прежде) не меняется. Рядом для того же раунда
--   пишется решение каталога присутствия (presence.py): кто из OFFICE_EXECUTOR_TIERS был
--   в комнате за 15 мин и пущен допуском. config — настройка каталога в каждой строке
--   (окно, tiers, время включения), чтобы сверка не путала выборки. Ключ раунда и
--   decided_at — общие с основной выборкой; measured_at — реальное время решения presence
--   (пусто у пропуска presence_skipped, когда не уложились в бюджет прохода). Ничего не
--   назначает.
-- Новая пустая таблица; прочее не меняется. Идемпотентна. Применять ДО выкладки кода.

\set ON_ERROR_STOP on

BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS office_dispatch_shadow_presence (
    id             BIGSERIAL    PRIMARY KEY,
    room           VARCHAR(64)  NOT NULL,
    task_id        VARCHAR(128) NOT NULL,
    offer_epoch    BIGINT       NOT NULL,
    round          SMALLINT     NOT NULL
                       CONSTRAINT ck_office_dispatch_shadow_presence_round
                       CHECK (round BETWEEN 1 AND 4),
    due_at         TIMESTAMP    NOT NULL,
    decided_at     TIMESTAMP    NOT NULL,
    reason         VARCHAR(32)  NOT NULL,
    rule_version   INTEGER,
    policy_version INTEGER,
    executor_ids   JSONB        NOT NULL DEFAULT '[]'::jsonb,
    legacy_holder  VARCHAR(64),
    config         VARCHAR(200) NOT NULL,
    measured_at    TIMESTAMP,
    CONSTRAINT uq_office_dispatch_shadow_presence_round
        UNIQUE (room, task_id, offer_epoch, round)
);
CREATE INDEX IF NOT EXISTS ix_office_dispatch_shadow_presence_at
    ON office_dispatch_shadow_presence (decided_at);

INSERT INTO schema_migrations (version, note)
VALUES ('083_office_shadow_presence',
        'office_dispatch_shadow_presence: вторая выборка тени по присутствию в комнате')
ON CONFLICT (version) DO NOTHING;

COMMIT;
