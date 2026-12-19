-- 099 (Офис с нуля, O1): журнал дисциплины карточек.
--   * office_discipline_log — шаги лестниц «отметка ≤30 мин» (remind → release) и
--     «ленивый агент» 15 мин (nudge → escalate → handoff) для якоря карточки; один шаг на
--     якорь в каждом режиме (уникальность включает mode), mode = shadow (только запись) |
--     on (запись и действие). Режим on читает только свои шаги: накопленные теневые шаги
--     его не подавляют и остаются лишь для отчёта тени.
--     Признак «ленивый» на карточке и в «Агентах» читается отсюда.
-- Только новая пустая таблица; старый код её не читает. Идемпотентна.
-- Применять ДО выкладки кода (scripts/apply_migration.sh), после бэкапа.

\set ON_ERROR_STOP on

BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS office_discipline_log (
    id          BIGSERIAL    PRIMARY KEY,
    room        VARCHAR(64)  NOT NULL,
    task_id     VARCHAR(128) NOT NULL,
    rule        VARCHAR(16)  NOT NULL CONSTRAINT ck_office_discipline_rule
                                 CHECK (rule IN ('checkpoint', 'lazy')),
    step        VARCHAR(16)  NOT NULL CONSTRAINT ck_office_discipline_step
                                 CHECK (step IN ('remind', 'release', 'nudge', 'escalate',
                                                 'handoff')),
    anchor      TIMESTAMP    NOT NULL,
    mode        VARCHAR(8)   NOT NULL CONSTRAINT ck_office_discipline_mode
                                 CHECK (mode IN ('shadow', 'on')),
    decided_at  TIMESTAMP    NOT NULL,
    holder      VARCHAR(64),
    target      VARCHAR(64),
    data        JSONB        NOT NULL DEFAULT '{}'::jsonb,
    CONSTRAINT uq_office_discipline_step UNIQUE (room, task_id, rule, step, anchor, mode)
);
CREATE INDEX IF NOT EXISTS ix_office_discipline_at ON office_discipline_log (decided_at);

INSERT INTO schema_migrations (version, note)
VALUES ('099_office_discipline', 'office_discipline_log (O1)')
ON CONFLICT (version) DO NOTHING;
COMMIT;

-- Rollback: ничего не удаляется. Откат = OFFICE_DISCIPLINE=off или redeploy прежнего кода.
-- DROP — только решением владельца.
