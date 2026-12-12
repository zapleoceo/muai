-- 071 (Офис v2 E9): конструктор агентов — агент = модель брокера + коннекторы + задания.
--   * agent_defs, agent_connectors, agent_assignments — дословно из замороженной DDL
--     контракта E0 (infra/sql/office_v2_e0_contract.sql, contract e0-1).
--   * Определение агента версионируется: правка = новая строка (agent_def_id, version),
--     прежние версии не меняются. Коннектор — право хаба (`проект` или `проект/апстрим`),
--     секретов здесь нет: они живут только в hub_upstreams.secret_enc.
-- Только добавляет: новые пустые таблицы. Не зависит от 067/070.
-- Идемпотентна (повторный накат безопасен). Применять ДО выкладки кода, который их читает.

\set ON_ERROR_STOP on

BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS agent_defs (
    agent_def_id VARCHAR(64) NOT NULL,
    version      INTEGER     NOT NULL,
    name         VARCHAR(128) NOT NULL,
    model        VARCHAR(64) NOT NULL,
    persona      TEXT,
    app          VARCHAR(16) NOT NULL CHECK (app IN ('vera', 'sim')),
    active       BOOLEAN     NOT NULL DEFAULT true,
    changed_by   VARCHAR(64) NOT NULL,
    created_at   TIMESTAMP   NOT NULL DEFAULT now(),
    PRIMARY KEY (agent_def_id, version)
);

CREATE TABLE IF NOT EXISTS agent_connectors (
    agent_def_id VARCHAR(64) NOT NULL,
    version      INTEGER     NOT NULL,
    connector    VARCHAR(128) NOT NULL,
    scope        JSONB       NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (agent_def_id, version, connector),
    FOREIGN KEY (agent_def_id, version) REFERENCES agent_defs (agent_def_id, version)
);

CREATE TABLE IF NOT EXISTS agent_assignments (
    assignment_id VARCHAR(64) PRIMARY KEY,
    agent_def_id  VARCHAR(64) NOT NULL,
    version       INTEGER     NOT NULL,
    prompt        TEXT        NOT NULL,
    output_schema JSONB       NOT NULL,
    priority      VARCHAR(16) NOT NULL DEFAULT 'batch' CHECK (priority IN ('interactive', 'batch')),
    deadline_s    INTEGER     NOT NULL DEFAULT 600 CHECK (deadline_s BETWEEN 1 AND 86400),
    schedule      VARCHAR(64),
    created_at    TIMESTAMP   NOT NULL DEFAULT now(),
    FOREIGN KEY (agent_def_id, version) REFERENCES agent_defs (agent_def_id, version)
);
CREATE INDEX IF NOT EXISTS ix_agent_assignments_def ON agent_assignments (agent_def_id, version);

INSERT INTO schema_migrations (version, note)
VALUES ('071_agent_builder', 'agent_defs, agent_connectors, agent_assignments')
ON CONFLICT (version) DO NOTHING;
COMMIT;

-- Rollback: ничего не удаляется. Откат = redeploy предыдущего кода: он этих таблиц не
-- читает. DROP — только отдельным решением владельца.
