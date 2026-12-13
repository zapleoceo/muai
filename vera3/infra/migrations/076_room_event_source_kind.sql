-- 076 (Офис v2): род автора события задачи — human | agent | service | test.
--   * room_task_events.source_kind — NULLABLE VARCHAR(16), без DEFAULT. Почему не
--     NOT NULL DEFAULT 'agent': (1) ADD COLUMN без DEFAULT — правка только каталога, без
--     перезаписи таблицы; (2) старые строки честно остаются NULL = «род неизвестен»: по ним
--     пульт держит запасную проверку по имени (e2e-, smoke-, watchdog-). DEFAULT 'agent'
--     записал бы сторожа и проверки в исполнители задним числом.
--   * room_oauth_grants.source_kind — NOT NULL DEFAULT 'agent': у гранта род обязан быть,
--     а все выданные до 076 гранты — агенты. Константный DEFAULT в PG 11+ тоже правка
--     каталога (fast default), таблица не перезаписывается.
--   * CHECK ставится NOT VALID (короткая блокировка на ALTER), а VALIDATE идёт отдельной
--     транзакцией: проверка существующих строк держит SHARE UPDATE EXCLUSIVE и не мешает
--     записи в журнал.
-- Только добавляет: ни DROP, ни UPDATE существующих строк. Идемпотентна (повторный накат
-- безопасен). Применять ДО выкладки кода, который пишет source_kind; старый код колонок не
-- знает и продолжает работать (NULL / DEFAULT).

\set ON_ERROR_STOP on

BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE room_task_events ADD COLUMN IF NOT EXISTS source_kind VARCHAR(16);
ALTER TABLE room_oauth_grants
    ADD COLUMN IF NOT EXISTS source_kind VARCHAR(16) NOT NULL DEFAULT 'agent';

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conname = 'ck_room_task_events_source_kind'
                     AND conrelid = 'room_task_events'::regclass) THEN
        ALTER TABLE room_task_events ADD CONSTRAINT ck_room_task_events_source_kind
            CHECK (source_kind IS NULL
                   OR source_kind IN ('human', 'agent', 'service', 'test')) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conname = 'ck_room_oauth_grants_source_kind'
                     AND conrelid = 'room_oauth_grants'::regclass) THEN
        ALTER TABLE room_oauth_grants ADD CONSTRAINT ck_room_oauth_grants_source_kind
            CHECK (source_kind IN ('human', 'agent', 'service', 'test')) NOT VALID;
    END IF;
END $$;

COMMIT;

BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE room_task_events VALIDATE CONSTRAINT ck_room_task_events_source_kind;
ALTER TABLE room_oauth_grants VALIDATE CONSTRAINT ck_room_oauth_grants_source_kind;

INSERT INTO schema_migrations (version, note)
VALUES ('076_room_event_source_kind',
        'room_task_events.source_kind (nullable) and room_oauth_grants.source_kind '
        '(default agent), CHECK human/agent/service/test')
ON CONFLICT (version) DO NOTHING;
COMMIT;

-- Rollback: ничего не удаляется. Откат = redeploy предыдущего кода: он колонок не читает,
-- запись в них без DEFAULT (журнал) оставляет NULL, гранты получают DEFAULT 'agent'.
-- Снять колонки (ALTER TABLE … DROP COLUMN source_kind) — только отдельным решением
-- владельца, после бэкапа.
