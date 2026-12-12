-- Офис v2, E0: замороженная схема новых таблиц (контракт для SOL A/B и Opus B).
-- НЕ миграция: на прод не накатывается. Каждый поток, которому нужна таблица, переносит её
-- блок дословно в свою добавляющую миграцию (068+); изменение схемы — отдельный PR
-- с согласия обоих семейств (docs/office-ports.md). Валидность проверяет
-- tests/integration/test_office_contract_ddl_pg.py на чистом Postgres.
-- Ссылки: room_lease_instances — миграция 067; room_tasks — 047+.

\set ON_ERROR_STOP on

-- Реестр исполнителей (E1, SOL B). executor_id = instance_id аренды.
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
CREATE INDEX IF NOT EXISTS ix_office_executors_ready ON office_executors (status, ready_until);

CREATE TABLE IF NOT EXISTS office_executor_events (
    id          BIGSERIAL   PRIMARY KEY,
    executor_id VARCHAR(64) NOT NULL REFERENCES office_executors (executor_id),
    at          TIMESTAMP   NOT NULL DEFAULT now(),
    kind        VARCHAR(32) NOT NULL,
    data        JSONB       NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS ix_office_executor_events_exec ON office_executor_events (executor_id, id);

-- Текущая эпоха оферов задачи (E3/E4, Opus A): диспетчер повышает её при каждом
-- перевыставлении; оферы прежних эпох принять нельзя.
CREATE TABLE IF NOT EXISTS office_task_dispatch (
    room        VARCHAR(64)  NOT NULL,
    task_id     VARCHAR(128) NOT NULL,
    offer_epoch BIGINT       NOT NULL DEFAULT 1 CHECK (offer_epoch >= 1),
    updated_at  TIMESTAMP    NOT NULL DEFAULT now(),
    PRIMARY KEY (room, task_id),
    FOREIGN KEY (room, task_id) REFERENCES room_tasks (room, task_id)
);

-- Оферы боевых задач (E3/E4, Opus A). office_accept в ОДНОЙ транзакции: room_tasks
-- FOR UPDATE → office_task_dispatch.offer_epoch = offer.offer_epoch → у задачи нет живой
-- аренды → offer.state 'sent' и не истёк → state 'accepted' + аренда на instance
-- (accepted_fencing). Повтор того же accept тем же executor возвращает accepted_fencing.
CREATE TABLE IF NOT EXISTS office_offers (
    offer_id         VARCHAR(64)  PRIMARY KEY,
    room             VARCHAR(64)  NOT NULL,
    task_id          VARCHAR(128) NOT NULL,
    executor_id      VARCHAR(64)  NOT NULL REFERENCES office_executors (executor_id),
    round            SMALLINT     NOT NULL CHECK (round >= 1),
    offer_epoch      BIGINT       NOT NULL,
    state            VARCHAR(16)  NOT NULL DEFAULT 'sent'
        CHECK (state IN ('sent', 'accepted', 'declined', 'expired', 'withdrawn')),
    reason           VARCHAR(32),
    accepted_fencing BIGINT,
    sent_at          TIMESTAMP    NOT NULL DEFAULT now(),
    expires_at       TIMESTAMP    NOT NULL,
    answered_at      TIMESTAMP,
    FOREIGN KEY (room, task_id) REFERENCES room_tasks (room, task_id),
    CHECK ((state = 'accepted') = (accepted_fencing IS NOT NULL))
);
-- не больше одного принятого офера на задачу и эпоху офера
CREATE UNIQUE INDEX IF NOT EXISTS uq_office_offers_accepted
    ON office_offers (room, task_id, offer_epoch) WHERE state = 'accepted';
CREATE INDEX IF NOT EXISTS ix_office_offers_open ON office_offers (executor_id, state, expires_at);

-- Пробы регистрации (E1, SOL B): без задачи, аренды, отчёта и зачёта SLA. Только
-- passed переводит enrolling → ready.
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

-- Правила маршрутизации (E2, SOL A): версионируются, правятся в пульте.
CREATE TABLE IF NOT EXISTS office_routing_rules (
    rule_id    BIGSERIAL   PRIMARY KEY,
    version    INTEGER     NOT NULL,
    task_type  VARCHAR(64) NOT NULL,
    candidates JSONB       NOT NULL,
    conditions JSONB       NOT NULL DEFAULT '{}'::jsonb,
    active     BOOLEAN     NOT NULL DEFAULT true,
    changed_by VARCHAR(64) NOT NULL,
    reason     TEXT        NOT NULL,
    created_at TIMESTAMP   NOT NULL DEFAULT now(),
    UNIQUE (task_type, version)
);

-- Закрепления Димы: выше авто и триажа, ниже доступов, квоты и текущей аренды.
CREATE TABLE IF NOT EXISTS office_task_pins (
    room        VARCHAR(64)  NOT NULL,
    task_id     VARCHAR(128) NOT NULL,
    executor_id VARCHAR(64)  REFERENCES office_executors (executor_id),
    model       VARCHAR(64),
    pinned_by   VARCHAR(64)  NOT NULL,
    reason      TEXT         NOT NULL,
    created_at  TIMESTAMP    NOT NULL DEFAULT now(),
    PRIMARY KEY (room, task_id),
    FOREIGN KEY (room, task_id) REFERENCES room_tasks (room, task_id),
    CHECK (executor_id IS NOT NULL OR model IS NOT NULL)
);

-- Результаты триажа (E5, SOL A; запись — TriageInbox Opus A): подсказки до accept, после
-- accept не отзывают. Расширение e0-2: offer_epoch + уникальный ключ.
CREATE TABLE IF NOT EXISTS office_triage_results (
    id          BIGSERIAL    PRIMARY KEY,
    room        VARCHAR(64)  NOT NULL,
    task_id     VARCHAR(128) NOT NULL,
    offer_epoch BIGINT       NOT NULL,
    task_type   VARCHAR(64),
    project     VARCHAR(64),
    complexity  VARCHAR(16),
    risk        VARCHAR(16),
    done_criteria TEXT,
    reassign_to VARCHAR(64),
    reason      TEXT         NOT NULL,
    source      VARCHAR(16)  NOT NULL CHECK (source IN ('model', 'rules')),
    model       VARCHAR(64),
    created_at  TIMESTAMP    NOT NULL DEFAULT now(),
    FOREIGN KEY (room, task_id) REFERENCES room_tasks (room, task_id)
);
CREATE INDEX IF NOT EXISTS ix_office_triage_task ON office_triage_results (room, task_id, id);
-- TriageInbox.record_before_accept (room #8686): одна запись совета на эпоху оферов задачи;
-- повтор и устаревшая эпоха отсекаются БД, а не кодом.
CREATE UNIQUE INDEX IF NOT EXISTS uq_office_triage_epoch
    ON office_triage_results (room, task_id, offer_epoch);

-- Ограничители (E7, Opus B): «выключено» касается только новых правил.
CREATE TABLE IF NOT EXISTS office_guards (
    guard_key  VARCHAR(64) PRIMARY KEY,
    mode       VARCHAR(16) NOT NULL DEFAULT 'observe' CHECK (mode IN ('off', 'observe', 'enforce')),
    version    INTEGER     NOT NULL DEFAULT 1,
    changed_by VARCHAR(64) NOT NULL,
    reason     TEXT        NOT NULL,
    updated_at TIMESTAMP   NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS office_guard_hits (
    id        BIGSERIAL    PRIMARY KEY,
    guard_key VARCHAR(64)  NOT NULL REFERENCES office_guards (guard_key),
    mode      VARCHAR(16)  NOT NULL,
    room      VARCHAR(64),
    task_id   VARCHAR(128),
    actor     VARCHAR(64),
    action    VARCHAR(64)  NOT NULL,
    would_block BOOLEAN    NOT NULL,
    data      JSONB        NOT NULL DEFAULT '{}'::jsonb,
    at        TIMESTAMP    NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_office_guard_hits_key ON office_guard_hits (guard_key, at);

-- Конструктор агентов (E9, P9): агент = модель брокера + коннекторы + задания.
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
