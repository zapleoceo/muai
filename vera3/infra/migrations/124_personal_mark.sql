-- 124: явная отметка «личное» на карточках Офиса и на входящих.
--
-- До неё личное определялось списком названий проектов в коде. Список остаётся в
-- vera_shared.room.personal только как значение по умолчанию для новых записей.
--
-- Колонки допускают NULL намеренно. Между накатом и выкладкой прежний код пишет
-- строки без отметки, и читатель решает по проекту, как раньше. Во входящих NULL
-- значит «ещё не решено» и читается как личное: обычным агентам входящие закрыты и сегодня.
--
-- Видимость карточек после наката определяет ровно прежний список. Повторный накат
-- заполняет только пустые отметки, решения владельца не трогает.
-- Накат до выкладки кода: scripts/apply_migration.sh infra/migrations/124_personal_mark.sql

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE room_tasks ADD COLUMN IF NOT EXISTS personal BOOLEAN;
ALTER TABLE inbox_items ADD COLUMN IF NOT EXISTS personal BOOLEAN;
COMMENT ON COLUMN room_tasks.personal IS 'видят только владелец, Дуэт и DOT; NULL — решает проект';
COMMENT ON COLUMN inbox_items.personal IS 'видят только владелец, Дуэт и DOT; NULL читается как личное';

-- Оба написания: lower() зависит от локали базы и может не тронуть кириллицу.
CREATE TEMP TABLE private_names ON COMMIT DROP AS
SELECT unnest(ARRAY[
    'personal', 'личные дела', 'личное', 'личные проекты', 'личные интеграции', 'устройства',
    'personal-travel', 'dot-pc', 'family', 'семья',
    'Личные дела', 'Личное', 'Личные проекты', 'Личные интеграции', 'Устройства', 'Семья']) AS name;

UPDATE room_tasks
SET personal = COALESCE(lower(btrim(project)) IN (SELECT name FROM private_names), FALSE)
WHERE personal IS NULL;

UPDATE inbox_items i
SET personal = TRUE
WHERE i.personal IS NULL
  AND (lower(btrim(i.kv_receipt ->> 'project')) IN (SELECT name FROM private_names)
       OR EXISTS (SELECT 1 FROM room_tasks t WHERE t.personal AND t.task_id = i.task_id));

INSERT INTO schema_migrations (version, note)
VALUES ('124_personal_mark', 'explicit personal mark on cards and incoming items')
ON CONFLICT (version) DO NOTHING;
COMMIT;
