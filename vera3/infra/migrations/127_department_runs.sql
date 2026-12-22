-- 127: события ИИ-департамента обычными строками вместо документов console_studio_items
-- (docs/ai-department.md, «Хранение и отправка»).
--   department_runs     — событие: источник, исполнитель, состояние, срочность (rank, 0 срочнее), итог, причина.
--   department_steps    — журнал шагов события.
--   department_calls    — ход модели: номер запроса (ticket) и точный запрос до отправки, задание Брокера, расход.
--   department_memory   — последний ответ разговора (был вид dep_memory).
--   department_prefetch — отпечаток данных, на которые модель уже ответила (dep_prefetch).
--   department_cursors  — позиции слушателя (dep_cursor).
-- Настройки dep_duty и dep_grant остаются на месте. Прежние строки копируются и не удаляются.
-- Повторный запуск не меняет уже перенесённое.
-- Граница переноса: транзакция берёт блокировку Studio (studio_team/repo.LOCK_KEY) и закрывает таблицу для записи.
-- После неё старое хранилище не принимает перенесённые виды: прежний код получает ошибку, а не теряет запись.
--
-- Накат:
--   1. docker stop vera3-dashboard
--   2. незавершённых событий нет (миграция проверяет это сама и иначе останавливается):
--      SELECT id, body->>'state' FROM console_studio_items
--      WHERE kind = 'dep_event' AND body->>'state' IN ('queued', 'sending', 'running', 'executing');
--   3. bash scripts/apply_migration.sh infra/migrations/127_department_runs.sql
--   4. сверить число строк, пары должны совпасть:
--      SELECT kind, count(*) FROM console_studio_items
--      WHERE kind IN ('dep_event', 'dep_memory', 'dep_prefetch', 'dep_cursor') GROUP BY kind;
--      SELECT (SELECT count(*) FROM department_runs), (SELECT count(*) FROM department_memory),
--             (SELECT count(*) FROM department_prefetch), (SELECT count(*) FROM department_cursors);
--   5. запустить новую версию dashboard
-- Откат: остановить dashboard, выполнить infra/migrations/rollback/127_department_runs.down.sql,
-- запустить прежнюю версию.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
SELECT pg_advisory_xact_lock(24298469670013263);  -- studio_team/repo.LOCK_KEY
LOCK TABLE console_studio_items IN SHARE ROW EXCLUSIVE MODE;

CREATE TABLE IF NOT EXISTS department_runs (
    id          TEXT      PRIMARY KEY,
    source      TEXT      NOT NULL,
    kind        TEXT      NOT NULL,
    external_id TEXT      NOT NULL,
    agent       TEXT,
    duty        TEXT,
    state       TEXT      NOT NULL,
    priority    TEXT      NOT NULL,
    rank        INTEGER   NOT NULL,
    created_at  TIMESTAMP NOT NULL,
    updated_at  TIMESTAMP NOT NULL,
    started_at  TIMESTAMP,
    answer      TEXT,
    error       TEXT,
    digest      TEXT      NOT NULL,
    data        JSONB     NOT NULL,
    actions     JSONB     NOT NULL,
    details     JSONB     NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_department_runs_time ON department_runs (updated_at);
CREATE INDEX IF NOT EXISTS ix_department_runs_state ON department_runs (state);
CREATE INDEX IF NOT EXISTS ix_department_runs_duty ON department_runs (duty, created_at);

CREATE TABLE IF NOT EXISTS department_steps (
    run_id  TEXT      NOT NULL REFERENCES department_runs (id) ON DELETE CASCADE,
    n       INTEGER   NOT NULL,
    at      TIMESTAMP NOT NULL,
    stage   TEXT      NOT NULL,
    message TEXT      NOT NULL,
    PRIMARY KEY (run_id, n)
);

CREATE TABLE IF NOT EXISTS department_calls (
    run_id            TEXT      NOT NULL REFERENCES department_runs (id) ON DELETE CASCADE,
    n                 INTEGER   NOT NULL,
    ticket            TEXT      NOT NULL,
    state             TEXT      NOT NULL,
    job_id            BIGINT,
    target            JSONB,
    request           JSONB,
    reply             JSONB,
    created_at        TIMESTAMP NOT NULL,
    sent_at           TIMESTAMP,
    model_served      TEXT,
    billing_type      TEXT,
    tokens_in         BIGINT,
    tokens_out        BIGINT,
    cache_read_tokens BIGINT,
    latency_ms        BIGINT,
    cost_usd          DOUBLE PRECISION,
    billed_usd        DOUBLE PRECISION,
    PRIMARY KEY (run_id, n)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_department_calls_ticket ON department_calls (ticket);
CREATE UNIQUE INDEX IF NOT EXISTS ux_department_calls_job ON department_calls (job_id);

CREATE TABLE IF NOT EXISTS department_memory (
    id         TEXT      PRIMARY KEY,
    answer     TEXT      NOT NULL,
    updated_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS department_prefetch (
    id         TEXT      PRIMARY KEY,
    digest     TEXT      NOT NULL,
    run_id     TEXT      NOT NULL,
    updated_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS department_cursors (
    id    TEXT   PRIMARY KEY,
    last  BIGINT NOT NULL,
    high  BIGINT,
    after JSONB,
    wait  JSONB
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM console_studio_items i WHERE i.kind = 'dep_event'
               AND i.body->>'state' IN ('queued', 'sending', 'running', 'executing')
               AND NOT EXISTS (SELECT 1 FROM department_runs r WHERE r.id = i.id)) THEN
        RAISE EXCEPTION '127: есть незавершённые события департамента, дождитесь их окончания и повторите';
    END IF;
END $$;

INSERT INTO department_runs (id, source, kind, external_id, agent, duty, state, priority, rank, created_at,
                             updated_at, started_at, answer, error, digest, data, actions, details)
SELECT i.id, body->>'source', body->>'kind', body->>'external_id', body->>'agent', body->>'duty', body->>'state',
       body->>'priority', 2,
       (body->>'created')::timestamptz AT TIME ZONE 'UTC', (body->>'at')::timestamptz AT TIME ZONE 'UTC',
       COALESCE(body->>'started_at',
                (SELECT min(step->>'at') FROM jsonb_array_elements(body->'trace') step
                 WHERE step->>'stage' = 'agent' AND step->>'message' LIKE 'Запрос №%'))::timestamptz AT TIME ZONE 'UTC',
       body->>'answer', body->>'error', body->>'digest', body->'data', body->'actions',
       body - ARRAY['id', 'source', 'kind', 'external_id', 'agent', 'duty', 'state', 'priority', 'created', 'at',
                    'started_at', 'answer', 'error', 'digest', 'data', 'actions', 'trace', 'jobs']
FROM console_studio_items i
WHERE i.kind = 'dep_event'
ON CONFLICT DO NOTHING;

INSERT INTO department_steps (run_id, n, at, stage, message)
SELECT i.id, step.n - 1, (step.item->>'at')::timestamptz AT TIME ZONE 'UTC', step.item->>'stage', step.item->>'message'
FROM console_studio_items i, jsonb_array_elements(i.body->'trace') WITH ORDINALITY AS step (item, n)
WHERE i.kind = 'dep_event'
ON CONFLICT DO NOTHING;

INSERT INTO department_calls (run_id, n, ticket, state, job_id, created_at)
SELECT i.id, job.n - 1, COALESCE(attempt.id, 'before-127:' || i.id || ':' || (job.n - 1)), 'done', job.item::bigint,
       COALESCE(attempt.body->>'at', i.body->>'at')::timestamptz AT TIME ZONE 'UTC'
FROM console_studio_items i
CROSS JOIN jsonb_array_elements_text(i.body->'jobs') WITH ORDINALITY AS job (item, n)
LEFT JOIN console_studio_items attempt ON attempt.kind = 'attempt' AND attempt.body->>'job_id' = job.item
WHERE i.kind = 'dep_event'
ON CONFLICT DO NOTHING;

INSERT INTO department_memory (id, answer, updated_at)
SELECT id, body->>'answer', (body->>'at')::timestamptz AT TIME ZONE 'UTC'
FROM console_studio_items WHERE kind = 'dep_memory'
ON CONFLICT DO NOTHING;

INSERT INTO department_prefetch (id, digest, run_id, updated_at)
SELECT id, body->>'digest', body->>'event', (body->>'at')::timestamptz AT TIME ZONE 'UTC'
FROM console_studio_items WHERE kind = 'dep_prefetch'
ON CONFLICT DO NOTHING;

INSERT INTO department_cursors (id, last, high, after, wait)
SELECT id, (body->>'last')::bigint, (body->>'high')::bigint, body->'after', body->'wait'
FROM console_studio_items WHERE kind = 'dep_cursor'
ON CONFLICT DO NOTHING;

CREATE OR REPLACE FUNCTION department_old_store_closed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Вид % хранится в таблицах department_* (миграция 127), нужна новая версия dashboard', NEW.kind;
END $$;
CREATE OR REPLACE TRIGGER department_old_store_closed BEFORE INSERT OR UPDATE ON console_studio_items
    FOR EACH ROW WHEN (NEW.kind IN ('dep_event', 'dep_memory', 'dep_prefetch', 'dep_cursor'))
    EXECUTE FUNCTION department_old_store_closed();

COMMIT;
