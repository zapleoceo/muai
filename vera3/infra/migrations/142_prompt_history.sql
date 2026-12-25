-- 142: история правок промптов в Пульте и шаблоны кода, от которых их правили. Только добавляет таблицу.
--
-- Отпечаток шаблона лежит рядом с текстом в console_studio_items (ключ base), прежний текст и текст
-- шаблона — здесь. Старые записи не переписываются: у них «неизвестно, от какой версии».
-- Накат: scripts/apply_migration.sh infra/migrations/142_prompt_history.sql, до выкладки кода: без таблицы
-- промпты читаются и работают, но сохранить правку нельзя.
-- Откат: infra/migrations/rollback/142_prompt_history.down.sql, после возврата прежнего кода.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS console_prompt_history (
    kind     VARCHAR(32)  NOT NULL,   -- как в console_studio_items
    id       VARCHAR(128) NOT NULL,
    version  BIGINT       NOT NULL,
    prompt   TEXT         NOT NULL,
    base     VARCHAR(64),             -- SHA-256 шаблона; NULL — неизвестно
    template TEXT,                    -- текст этого шаблона, если он тогда был в коде
    action   VARCHAR(8)   NOT NULL,   -- before, edit, take, keep, undo
    at       TIMESTAMP    NOT NULL DEFAULT (now() AT TIME ZONE 'utc'),
    PRIMARY KEY (kind, id, version)
);

COMMIT;
