-- 165: room_tasks.brief — ТЗ карточки отдельно от следующего шага; room_tasks.links — связи «связана» и «дубль».
--
-- next_action меняет каждый исполнитель, а служба дописывает в него отметку о выпуске, и ТЗ терялось.
-- brief заполняется при заведении карточки, дальше его меняет только PM, когда пишет новое ТЗ.
-- links: [{task_id, kind: related|duplicate}]. «Блокирует» остаётся в depends_on.
-- Прежним карточкам ТЗ восстанавливается по журналу: полное ТЗ PM, иначе первый текст до правки,
-- иначе нынешний next_action без отметки о выпуске.
-- Накат до выкладки кода: новый код читает колонки. Прежний код о них не знает и работает как раньше.
-- Откат: infra/migrations/rollback/165_room_task_brief_links.down.sql.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE room_tasks ADD COLUMN IF NOT EXISTS brief TEXT;
ALTER TABLE room_tasks ADD COLUMN IF NOT EXISTS links JSONB NOT NULL DEFAULT '[]'::jsonb;
COMMENT ON COLUMN room_tasks.brief IS 'ТЗ: первый текст поручения или ТЗ от PM; отчёты и выпуск его не меняют';
COMMENT ON COLUMN room_tasks.links IS 'связи с другими карточками: [{task_id, kind: related|duplicate}]';

WITH whole AS (
    SELECT DISTINCT ON (room, task_id) room, task_id, text
    FROM room_task_events
    WHERE kind = 'metadata_updated' AND source_kind = 'service' AND agent = 'office_dashboard'
      AND data->>'action' = 'full_brief' AND text <> ''
    ORDER BY room, task_id, id DESC
), first_text AS (
    SELECT DISTINCT ON (room, task_id) room, task_id, data->'before'->>'next_action' AS text
    FROM room_task_events
    WHERE kind IN ('metadata_updated', 'progress') AND data->'before'->>'next_action' <> ''
    ORDER BY room, task_id, id
), found AS (
    SELECT t.room, t.task_id, COALESCE(w.text, f.text, t.next_action) AS text
    FROM room_tasks t
    LEFT JOIN whole w USING (room, task_id)
    LEFT JOIN first_text f USING (room, task_id)
)
UPDATE room_tasks t
SET brief = CASE WHEN strpos(found.text, E'\n\nПрежнее задание, только для сверки критериев:\n') > 0
                 THEN split_part(found.text, E'\n\nПрежнее задание, только для сверки критериев:\n', 2)
                 ELSE found.text END
FROM found
WHERE t.room = found.room AND t.task_id = found.task_id AND t.brief IS NULL AND found.text IS NOT NULL;

INSERT INTO schema_migrations (version, note)
VALUES ('165_room_task_brief_links', 'room_tasks.brief и links: ТЗ отдельно от шага, связи карточек')
ON CONFLICT (version) DO NOTHING;

COMMIT;
