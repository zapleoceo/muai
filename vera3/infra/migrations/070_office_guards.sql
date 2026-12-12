-- 070 (Офис v2 E7): ограничители off / observe / enforce.
--   * office_guards, office_guard_hits — дословно из замороженной DDL контракта E0
--     (infra/sql/office_v2_e0_contract.sql, PR #132, contract e0-1).
--   * office_guard_changes — журнал настроек (кто / что / почему / откат): каждая смена
--     режима — новая версия, откат — тоже новая версия со ссылкой rollback_of. Без него
--     у office_guards (одна строка на ключ) не из чего восстанавливать прежний режим.
--   * Начальные строки: все ограничители каталога в режиме observe, версия 1
--     (решение Димы 12.12: реализовать всё, включать — самому в пульте).
-- Только добавляет: новые пустые таблицы, существующие не трогаются. Не зависит от 067.
-- Идемпотентна (повторный накат безопасен). Применять ДО выкладки кода, который их читает.

\set ON_ERROR_STOP on

BEGIN;
SET LOCAL lock_timeout = '5s';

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

CREATE TABLE IF NOT EXISTS office_guard_changes (
    id          BIGSERIAL   PRIMARY KEY,
    guard_key   VARCHAR(64) NOT NULL REFERENCES office_guards (guard_key),
    version     INTEGER     NOT NULL CHECK (version >= 1),
    mode        VARCHAR(16) NOT NULL CHECK (mode IN ('off', 'observe', 'enforce')),
    prev_mode   VARCHAR(16) CHECK (prev_mode IN ('off', 'observe', 'enforce')),
    changed_by  VARCHAR(64) NOT NULL,
    reason      TEXT        NOT NULL,
    rollback_of INTEGER,
    at          TIMESTAMP   NOT NULL DEFAULT now(),
    UNIQUE (guard_key, version)
);

INSERT INTO office_guards (guard_key, mode, version, changed_by, reason)
VALUES ('backup_before_delete', 'observe', 1, 'system', 'E7 default: observe'),
       ('protected_branch', 'observe', 1, 'system', 'E7 default: observe'),
       ('sim_live_call_deploy', 'observe', 1, 'system', 'E7 default: observe'),
       ('money_and_secrets', 'observe', 1, 'system', 'E7 default: observe'),
       ('untrusted_source_effect', 'observe', 1, 'system', 'E7 default: observe')
ON CONFLICT (guard_key) DO NOTHING;

INSERT INTO office_guard_changes (guard_key, version, mode, prev_mode, changed_by, reason)
SELECT guard_key, 1, 'observe', NULL, 'system', 'E7 default: observe'
FROM office_guards
WHERE version = 1 AND changed_by = 'system'
ON CONFLICT (guard_key, version) DO NOTHING;

INSERT INTO schema_migrations (version, note)
VALUES ('070_office_guards',
        'office_guards, office_guard_hits, office_guard_changes; catalog seeded in observe')
ON CONFLICT (version) DO NOTHING;
COMMIT;

-- Rollback: ничего не удаляется. Откат = redeploy предыдущего кода: он этих таблиц не
-- читает. Выключить все ограничители без отката кода — режим off в пульте (новая версия).
-- DROP — только отдельным решением владельца.
