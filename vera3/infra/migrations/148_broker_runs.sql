-- 148: прогоны серверных исполнителей и паузы вне памяти бота. Только добавляет две таблицы.
--
-- office_broker_runs: по ней новый цикл бота подхватывает идущий прогон, а неясный сверяет с Брокером.
-- Уникальный индекс не даёт одной карточке два незаконченных прогона. Журнал карточек не меняется.
-- office_broker_pauses: паузы после сбоев сервера и до сброса лимита подписки.
-- Накат: scripts/apply_migration.sh infra/migrations/148_broker_runs.sql, до выкладки кода: без таблиц
-- прогоны не ставятся. Первая выкладка: сначала дождаться конца идущих прогонов, прежний код их отменяет.
-- Накатывать можно и после 150: таблицы новые, общего у миграций нет.
-- Откат: infra/migrations/rollback/148_broker_runs.down.sql, после возврата прежнего кода.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS office_broker_runs (
    key             VARCHAR(255) PRIMARY KEY,  -- ключ постановки, по нему Брокер узнаёт прогон
    room            VARCHAR(64)  NOT NULL,
    task_id         VARCHAR(128) NOT NULL,
    principal       VARCHAR(64)  NOT NULL,     -- кто поставил
    holder_instance VARCHAR(64)  NOT NULL,     -- кто ведёт сейчас
    fencing         BIGINT       NOT NULL,     -- и под какой арендой
    run_id          BIGINT,                    -- NULL: ответ на постановку не получен
    state           VARCHAR(16)  NOT NULL,     -- submitting, started, settled, refused, checked, continued,
                                               -- card_closed, cancel_sent, unreadable
    request         JSONB,                     -- точный запрос для повтора, стирается с концом прогона
    context         JSONB        NOT NULL DEFAULT '{}'::jsonb,  -- текст карточки, стирается вместе с request
    checks          INTEGER      NOT NULL DEFAULT 0,  -- неудачных сверок подряд
    unclear_since   TIMESTAMP,
    unclear_reason  TEXT,
    started_at      TIMESTAMP    NOT NULL,
    updated_at      TIMESTAMP    NOT NULL,
    finished_at     TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_office_broker_runs_unfinished
    ON office_broker_runs (room, task_id) WHERE finished_at IS NULL;

CREATE TABLE IF NOT EXISTS office_broker_pauses (
    principal  VARCHAR(64)  NOT NULL,
    account_id VARCHAR(64)  NOT NULL,
    scope      VARCHAR(64)  NOT NULL,   -- *: весь исполнитель, @quota: лимит подписки, иначе проект
    until      TIMESTAMP    NOT NULL,
    streak     INTEGER      NOT NULL DEFAULT 0,
    PRIMARY KEY (principal, account_id, scope)
);

COMMIT;
