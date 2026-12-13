-- 074 (Офис v2 E1): серверная политика допусков и правила маршрутизации для тени.
--   * office_project_grants — кому из принципалов (имя токена) разрешены задачи проекта
--     в комнате. Только дописывание: новая версия = новая строка, текущая — с наибольшей
--     версией; все версии и есть журнал (кто, когда, почему). Нет строки или пустой
--     principals — «никому», а не «всем». project — канонический ключ (trim + casefold,
--     непустой ASCII, как KEY_RE в коде): Vera и vera — один допуск.
--   * office_routing_rules — блок контракта e0-1 (infra/sql/office_v2_e0_contract.sql)
--     дословно: версионированные правила по типу задачи, candidates — порядок tier.
--   * office_dispatch_shadow.policy_version — атрибут теневого решения: версия допуска,
--     при которой оно принято (room #8791). Не часть ключа: запись идентифицирует раунд
--     (room, task_id, offer_epoch, round). Nullable, старые строки и код не затрагивает.
-- Новые пустые таблицы и одна nullable-колонка; прочее не меняется. Идемпотентна.
-- Применять ДО выкладки кода (scripts/apply_migration.sh), после бэкапа; старый код
-- таблиц не читает.

\set ON_ERROR_STOP on

BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS office_project_grants (
    room       VARCHAR(64) NOT NULL,
    project    VARCHAR(64) NOT NULL CONSTRAINT ck_office_project_grants_key
                               CHECK (project ~ '^[a-z0-9][a-z0-9_.-]{0,63}$'),
    version    INTEGER     NOT NULL CONSTRAINT ck_office_project_grants_version
                               CHECK (version >= 1),
    principals JSONB       NOT NULL DEFAULT '[]'::jsonb
                               CONSTRAINT ck_office_project_grants_principals
                               CHECK (jsonb_typeof(principals) = 'array'),
    changed_by VARCHAR(64) NOT NULL,
    reason     TEXT        NOT NULL,
    created_at TIMESTAMP   NOT NULL DEFAULT now(),
    PRIMARY KEY (room, project, version)
);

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

ALTER TABLE office_dispatch_shadow ADD COLUMN IF NOT EXISTS policy_version INTEGER;

INSERT INTO schema_migrations (version, note)
VALUES ('074_office_routing_policy', 'office_project_grants, office_routing_rules, office_dispatch_shadow.policy_version')
ON CONFLICT (version) DO NOTHING;
COMMIT;

-- Rollback: ничего не удаляется. Откат = OFFICE_DISPATCH=old (тень не пишет) или redeploy
-- прежнего кода. DROP — только отдельным решением владельца.
