-- 160: room_tasks.steps — шаги большой работы внутри одной карточки.
--
-- Большая работа остаётся одной карточкой: один исполнитель, одна аренда, один отчёт владельцу.
-- Список [{text, done, ref?}] пишет и меняет сам исполнитель через task_update. Закрытию карточки
-- шаги не мешают, поэтому проверок на длину, число и отметки здесь нет.
-- У прежних карточек список пустой, и в ответах его нет.
-- Накат до выкладки кода: новый код читает колонку. Прежний код о ней не знает и работает как раньше.
-- Откат: infra/migrations/rollback/160_room_task_steps.down.sql.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE room_tasks ADD COLUMN IF NOT EXISTS steps JSONB NOT NULL DEFAULT '[]'::jsonb;
COMMENT ON COLUMN room_tasks.steps IS 'шаги большой работы: [{text, done, ref?}], ведёт исполнитель';

INSERT INTO schema_migrations (version, note)
VALUES ('160_room_task_steps', 'room_tasks.steps: шаги большой работы внутри карточки')
ON CONFLICT (version) DO NOTHING;

COMMIT;
