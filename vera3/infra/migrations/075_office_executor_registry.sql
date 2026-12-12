-- 075 (Офис v2 E1): реестр исполнителей для тени — блоки контракта e0-1
-- (infra/sql/office_v2_e0_contract.sql) дословно плюс одна колонка:
--   * office_executors — исполнитель = экземпляр аренды (executor_id = instance_id);
--     статус, tier и готовность ставит сервер; projects_available — заявка клиента,
--     в снимок маршрутизации она не попадает без серверной проверки (room #8791).
--     Расширение e0-3: epoch — эпоха экземпляра, при которой выставлен статус; после
--     resume (эпоха экземпляра выросла) прежняя готовность недействительна.
--   * office_executor_events — журнал переходов (hello, проба, состояние).
--   * office_probes — пробы живости без задачи, аренды и зачёта SLA; хранится дайджест.
-- Только новые пустые таблицы; прочее не меняется. Идемпотентна.
-- Применять ДО выкладки кода (scripts/apply_migration.sh), после бэкапа и после 074;
-- старый код таблиц не читает.

\set ON_ERROR_STOP on

BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS office_executors (
    executor_id        VARCHAR(64)  PRIMARY KEY REFERENCES room_lease_instances (instance_id),
    principal          VARCHAR(64)  NOT NULL,
    runtime            VARCHAR(64)  NOT NULL,
    machine            VARCHAR(128) NOT NULL,
    account            VARCHAR(64),
    agent_def_id       VARCHAR(64),
    status             VARCHAR(16)  NOT NULL DEFAULT 'enrolling'
        CHECK (status IN ('enrolling', 'ready', 'busy', 'sleeping', 'quota', 'offline',
                          'disabled')),
    projects_available JSONB        NOT NULL DEFAULT '[]'::jsonb,
    max_parallel       SMALLINT     NOT NULL DEFAULT 1 CHECK (max_parallel BETWEEN 1 AND 16),
    capabilities       JSONB        NOT NULL DEFAULT '[]'::jsonb,
    tier               VARCHAR(32)  NOT NULL DEFAULT 'probe',
    quota_state        VARCHAR(16)  NOT NULL DEFAULT 'ok'
        CHECK (quota_state IN ('ok', 'low', 'exhausted')),
    quota_reset_at     TIMESTAMP,
    paused_until       TIMESTAMP,
    ready_until        TIMESTAMP,
    last_seen_at       TIMESTAMP    NOT NULL DEFAULT now(),
    created_at         TIMESTAMP    NOT NULL DEFAULT now()
);
ALTER TABLE office_executors ADD COLUMN IF NOT EXISTS epoch BIGINT NOT NULL DEFAULT 1;
CREATE INDEX IF NOT EXISTS ix_office_executors_ready ON office_executors (status, ready_until);

CREATE TABLE IF NOT EXISTS office_executor_events (
    id          BIGSERIAL   PRIMARY KEY,
    executor_id VARCHAR(64) NOT NULL REFERENCES office_executors (executor_id),
    at          TIMESTAMP   NOT NULL DEFAULT now(),
    kind        VARCHAR(32) NOT NULL,
    data        JSONB       NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS ix_office_executor_events_exec ON office_executor_events (executor_id, id);

CREATE TABLE IF NOT EXISTS office_probes (
    probe_id      VARCHAR(64)  PRIMARY KEY,
    executor_id   VARCHAR(64)  NOT NULL REFERENCES office_executors (executor_id),
    epoch         BIGINT       NOT NULL,
    challenge_sha256 VARCHAR(64) NOT NULL,
    state         VARCHAR(16)  NOT NULL DEFAULT 'sent'
        CHECK (state IN ('sent', 'passed', 'failed', 'expired')),
    sent_at       TIMESTAMP    NOT NULL DEFAULT now(),
    expires_at    TIMESTAMP    NOT NULL,
    answered_at   TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_office_probes_exec ON office_probes (executor_id, state);

INSERT INTO schema_migrations (version, note)
VALUES ('075_office_executor_registry', 'office_executors, office_executor_events, office_probes')
ON CONFLICT (version) DO NOTHING;
COMMIT;

-- Rollback: ничего не удаляется. Откат = redeploy прежнего кода (инструменты office_*
-- исчезнут, тень вернётся к NoExecutors/EmptyDirectory). DROP — только решением владельца.
