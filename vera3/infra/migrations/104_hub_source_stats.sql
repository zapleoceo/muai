-- H2 «Логика агентов» (T1 §18.3 п.3): подсказка helps_with — какие коннекторы реально
-- помогали агенту для данной цели. Только добавляющая, идемпотентная.
-- 1) hub_source_stats: на агента, цель и коннектор — сколько вызовов через hub_call,
--    средняя длительность, сколько раз агент отметил источник полезным, когда последний раз.
-- 2) hub_source_reports: отметки «пригодился / нет» по прогону агента. Первичный ключ
--    (agent, run_id, connector, purpose) делает повтор отчёта того же прогона пустым:
--    счётчик useful растёт один раз, первая отметка прогона не перезаписывается.
-- Статистика своя у каждого агента: в каталог агента попадают только его строки.
-- Код пишет сюда только при HUB_SOURCE_STATS=on; до применения миграции флаг не включать.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS hub_source_stats (
    agent          VARCHAR(32) NOT NULL,
    purpose        VARCHAR(64) NOT NULL,
    connector      VARCHAR(40) NOT NULL,
    calls          INTEGER     NOT NULL DEFAULT 0,
    useful         INTEGER     NOT NULL DEFAULT 0,
    avg_ms         INTEGER     NOT NULL DEFAULT 0,
    last_useful_at TIMESTAMP,
    updated_at     TIMESTAMP   NOT NULL DEFAULT NOW(),
    PRIMARY KEY (agent, purpose, connector)
);

CREATE INDEX IF NOT EXISTS ix_hub_source_stats_helps
    ON hub_source_stats (agent, connector, useful DESC) WHERE useful > 0;

CREATE TABLE IF NOT EXISTS hub_source_reports (
    agent      VARCHAR(32) NOT NULL,
    run_id     VARCHAR(64) NOT NULL,
    connector  VARCHAR(40) NOT NULL,
    purpose    VARCHAR(64) NOT NULL,
    useful     BOOLEAN     NOT NULL,
    created_at TIMESTAMP   NOT NULL DEFAULT NOW(),
    PRIMARY KEY (agent, run_id, connector, purpose)
);

INSERT INTO schema_migrations (version, note)
VALUES ('104_hub_source_stats', 'H2: статистика источников агентов (helps_with), отчёты прогонов')
ON CONFLICT (version) DO NOTHING;

COMMIT;

-- Откат без потери данных: таблицы переименовываются, а не удаляются; код с выключенным
-- HUB_SOURCE_STATS их не читает. Повторное применение 104 после отката создаёт пустые таблицы,
-- прежние данные остаются в *_rb104.
-- Rollback: BEGIN; ALTER TABLE hub_source_stats RENAME TO hub_source_stats_rb104; ALTER INDEX hub_source_stats_pkey RENAME TO hub_source_stats_rb104_pkey; ALTER INDEX ix_hub_source_stats_helps RENAME TO ix_hub_source_stats_helps_rb104; ALTER TABLE hub_source_reports RENAME TO hub_source_reports_rb104; ALTER INDEX hub_source_reports_pkey RENAME TO hub_source_reports_rb104_pkey; DELETE FROM schema_migrations WHERE version = '104_hub_source_stats'; COMMIT;
