-- 132: журнал расчёта числа серверных исполнителей (broker_scale_log.py). Только добавляет таблицу.
--
-- Раньше расчёт `broker scale` писался только в журнал контейнера бота и пропадал при каждой выкладке.
-- Строка — при смене решения и не реже раза в 15 минут на исполнителя, только при OFFICE_BROKER_AUTOSCALE
-- shadow или on. Строки старше 30 дней удаляет сам код записи. Секретов и отпечатков подписки нет.
-- Накат: scripts/apply_migration.sh infra/migrations/132_broker_scale_log.sql (до выкладки кода: без таблицы
-- код пишет предупреждение в журнал и продолжает работу).
-- Откат: infra/migrations/rollback/132_broker_scale_log.down.sql (код можно не возвращать, запись просто не идёт).

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS office_broker_scale_log (
    id               BIGSERIAL        PRIMARY KEY,
    at               TIMESTAMP        NOT NULL,           -- UTC
    mode             VARCHAR(8)       NOT NULL CHECK (mode IN ('shadow', 'on')),
    principal        VARCHAR(64)      NOT NULL,
    n_limit          INTEGER          NOT NULL,           -- N: идущие плюс новые
    new_runs         INTEGER          NOT NULL,
    known            BOOLEAN          NOT NULL,           -- false — сведений не хватило
    reasons          JSONB            NOT NULL DEFAULT '[]',
    mem_available_mb DOUBLE PRECISION,                    -- худшее за окно замеров
    swap_used_mb     DOUBLE PRECISION,
    swap_total_mb    DOUBLE PRECISION,
    left_5h          DOUBLE PRECISION,                    -- остаток окна, %
    left_week        DOUBLE PRECISION
);
CREATE INDEX IF NOT EXISTS ix_office_broker_scale_log_at ON office_broker_scale_log (at);
CREATE INDEX IF NOT EXISTS ix_office_broker_scale_log_principal ON office_broker_scale_log (principal, at);

COMMIT;
