-- 077 (Офис v2 E1): проверка доступа к проекту самим исполнителем
-- (docs/office-workspace-access.md, Dot room #8826, #8939).
--   * office_access_workspaces — workspace, которые владелец разрешил (access_workspaces_cli):
--     room/project/repo, принципал и машина, путь checkout. Отзыв — revoked_at;
--     строки не удаляются.
--   * office_access_probes — одноразовые пробы доступа (хранится sha256 nonce) под привязку
--     AccessBinding конкретного экземпляра; TTL 60 с; used_at ставит первая попытка под
--     FOR UPDATE.
--   * office_access_results — последний принятый ответ исполнителя на (room, instance,
--     project); действителен, пока не истёк и привязки совпадают с серверной правдой.
-- Ключей и секретов нет: ответ принимается только от того экземпляра (токен + handle),
-- за которым закреплена проба. Только новые пустые таблицы. Идемпотентна.
-- Применять ДО выкладки кода (scripts/apply_migration.sh), после бэкапа и после 076;
-- старый код таблиц не читает. Инструменты остаются выключены (OFFICE_ACCESS_TOOLS пуст).

\set ON_ERROR_STOP on

BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS office_access_workspaces (
    workspace_id  VARCHAR(64)  PRIMARY KEY,
    room          VARCHAR(64)  NOT NULL,
    project_key   VARCHAR(64)  NOT NULL,
    repo          VARCHAR(200) NOT NULL,
    principal     VARCHAR(64)  NOT NULL,
    machine       VARCHAR(128) NOT NULL,
    path          VARCHAR(400) NOT NULL,
    created_by    VARCHAR(64)  NOT NULL,
    reason        TEXT         NOT NULL,
    created_at    TIMESTAMP    NOT NULL DEFAULT now(),
    revoked_at    TIMESTAMP,
    revoked_by    VARCHAR(64),
    revoke_reason TEXT
);

CREATE TABLE IF NOT EXISTS office_access_probes (
    nonce_sha256  VARCHAR(64)  PRIMARY KEY,
    room          VARCHAR(64)  NOT NULL,
    project_key   VARCHAR(64)  NOT NULL,
    repo          VARCHAR(200) NOT NULL,
    principal     VARCHAR(64)  NOT NULL,
    workspace_id  VARCHAR(64)  NOT NULL,
    instance_id   VARCHAR(64)  NOT NULL,
    epoch         BIGINT       NOT NULL,
    grant_version INTEGER      NOT NULL,
    issued_at     TIMESTAMP    NOT NULL,
    expires_at    TIMESTAMP    NOT NULL,
    used_at       TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_office_access_probes_expiry ON office_access_probes (expires_at);

CREATE TABLE IF NOT EXISTS office_access_results (
    room          VARCHAR(64)  NOT NULL,
    project_key   VARCHAR(64)  NOT NULL,
    repo          VARCHAR(200) NOT NULL,
    principal     VARCHAR(64)  NOT NULL,
    workspace_id  VARCHAR(64)  NOT NULL,
    instance_id   VARCHAR(64)  NOT NULL,
    epoch         BIGINT       NOT NULL,
    grant_version INTEGER      NOT NULL,
    nonce_sha256  VARCHAR(64)  NOT NULL,
    verified_at   TIMESTAMP    NOT NULL,
    expires_at    TIMESTAMP    NOT NULL,
    evidence      JSONB        NOT NULL DEFAULT '{}'::jsonb,
    accepted_at   TIMESTAMP    NOT NULL DEFAULT now(),
    CONSTRAINT pk_office_access_results PRIMARY KEY (room, instance_id, project_key)
);
CREATE INDEX IF NOT EXISTS ix_office_access_results_workspace
    ON office_access_results (workspace_id);

INSERT INTO schema_migrations (version, note)
VALUES ('077_office_workspace_access',
        'office_access_workspaces, office_access_probes, office_access_results')
ON CONFLICT (version) DO NOTHING;
COMMIT;

-- Rollback: ничего не удаляется. Откат = redeploy прежнего кода (инструменты
-- office_access_* исчезнут; PgProjectAccess в проде не подключён). DROP — только
-- решением владельца.
