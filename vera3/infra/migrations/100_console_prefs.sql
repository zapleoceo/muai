-- K1 «Живое обновление» (docs/console-live-store.md). Только добавляющая.
-- 1) console_prefs: настройки владельца пульта (окна K2, область, вид доски) на сервере.
-- 2) NOTIFY console_live с именем темы: поток пульта просыпается сразу, а не по опросу раз в 2 с.
--    Сигнал без данных: что изменилось, поток читает пробой курсора темы.
--    Продления аренды (heartbeat) не будят: на экране они ничего не меняют.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS console_prefs (
    key        VARCHAR(64) PRIMARY KEY,
    value      JSONB       NOT NULL,
    updated_at TIMESTAMP   NOT NULL DEFAULT (now() AT TIME ZONE 'UTC')
);

CREATE OR REPLACE FUNCTION console_live_notify() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    -- Одинаковые NOTIFY в одной транзакции Postgres склеивает: пачка строк = один сигнал.
    PERFORM pg_notify('console_live', TG_ARGV[0]);
    RETURN NULL;
END $$;

CREATE OR REPLACE TRIGGER console_live_tasks AFTER INSERT ON room_task_events
FOR EACH ROW WHEN (NEW.kind <> 'heartbeat') EXECUTE FUNCTION console_live_notify('tasks');

CREATE OR REPLACE TRIGGER console_live_inbox_events AFTER INSERT ON events
FOR EACH STATEMENT EXECUTE FUNCTION console_live_notify('inbox');

CREATE OR REPLACE TRIGGER console_live_inbox_items AFTER INSERT OR UPDATE ON console_studio_items
FOR EACH ROW WHEN (NEW.kind LIKE 'inbox%') EXECUTE FUNCTION console_live_notify('inbox');

-- Хранилище Входящих (I1, миграция 090): его пишет и зеркало 091, и будущие прямые писатели (I2).
DO $$
BEGIN
    IF to_regclass('public.inbox_items') IS NOT NULL THEN
        CREATE OR REPLACE TRIGGER console_live_inbox_store AFTER INSERT OR UPDATE OR DELETE ON inbox_items
        FOR EACH STATEMENT EXECUTE FUNCTION console_live_notify('inbox');
    END IF;
END $$;

CREATE OR REPLACE TRIGGER console_live_prefs AFTER INSERT OR UPDATE OR DELETE ON console_prefs
FOR EACH STATEMENT EXECUTE FUNCTION console_live_notify('prefs');

COMMIT;
