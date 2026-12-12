-- 068 (Офис v2 E1): диспетчер в тени.
--   * office_task_dispatch — блок контракта e0-1 (infra/sql/office_v2_e0_contract.sql)
--     дословно: текущая эпоха оферов задачи, по ней CAS office_accept (E4). Тень её
--     только читает и строк не создаёт.
--   * office_dispatch_shadow — теневые решения: кому диспетчер предложил бы задачу в
--     раунде 1..4 (0/5/10/15 с). Ничего не назначает; уникальность (задача, эпоха, раунд)
--     делает запись идемпотентной при двух проходах сразу и после рестарта.
-- Только новые пустые таблицы; room_tasks и прочее не меняются. Идемпотентна.
-- Применять ДО выкладки кода (scripts/apply_migration.sh), после бэкапа; старый код
-- таблиц не читает.

\set ON_ERROR_STOP on

BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS office_task_dispatch (
    room        VARCHAR(64)  NOT NULL,
    task_id     VARCHAR(128) NOT NULL,
    offer_epoch BIGINT       NOT NULL DEFAULT 1 CHECK (offer_epoch >= 1),
    updated_at  TIMESTAMP    NOT NULL DEFAULT now(),
    PRIMARY KEY (room, task_id),
    FOREIGN KEY (room, task_id) REFERENCES room_tasks (room, task_id)
);

CREATE TABLE IF NOT EXISTS office_dispatch_shadow (
    id            BIGSERIAL    PRIMARY KEY,
    room          VARCHAR(64)  NOT NULL,
    task_id       VARCHAR(128) NOT NULL,
    offer_epoch   BIGINT       NOT NULL,
    round         SMALLINT     NOT NULL CONSTRAINT ck_office_dispatch_shadow_round
                                   CHECK (round BETWEEN 1 AND 4),
    due_at        TIMESTAMP    NOT NULL,
    decided_at    TIMESTAMP    NOT NULL,
    reason        VARCHAR(32)  NOT NULL,
    rule_version  INTEGER,
    executor_ids  JSONB        NOT NULL DEFAULT '[]'::jsonb,
    legacy_holder VARCHAR(64),
    CONSTRAINT uq_office_dispatch_shadow_round UNIQUE (room, task_id, offer_epoch, round)
);
CREATE INDEX IF NOT EXISTS ix_office_dispatch_shadow_at ON office_dispatch_shadow (decided_at);

INSERT INTO schema_migrations (version, note)
VALUES ('068_office_dispatch_shadow', 'office_task_dispatch, office_dispatch_shadow')
ON CONFLICT (version) DO NOTHING;
COMMIT;

-- Rollback: ничего не удаляется. Откат = OFFICE_DISPATCH=old (тень не пишет) или redeploy
-- прежнего кода. DROP — только отдельным решением владельца.
