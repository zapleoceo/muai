-- 155: сотрудник Студии staff-pulse убран из проекта по решению владельца (docs/vera-studio.md).
-- Удаляются его профили agent_defs, политика, назначения инструментов и планы, состоящие только из его этапов.
-- Из peers других сотрудников и из этапов выключенных планов он вычёркивается. Ревизии документов не растут:
-- этапы планов закреплены за ревизией политики, а стартовые записи должны остаться совпадающими с seed.
-- Журнал прошлых запусков (run, attempt, dep_event) не меняется. Идемпотентна.
-- destructive-ok: удаляется только выключенный staff-pulse и его настройки; прежний код работает без них
-- Накат делает выкладка; вручную: scripts/apply_migration.sh infra/migrations/155_remove_staff_pulse.sql
-- Откат: только из копии базы перед миграцией (infra/migrations/rollback/155_remove_staff_pulse.down.sql).

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
-- Тот же замок, под которым пульт меняет документы Студии (vera_shared.db.studio_state.LOCK_KEY).
SELECT pg_advisory_xact_lock(24298469670013263);  -- studio_state.LOCK_KEY

DELETE FROM console_studio_items
 WHERE kind IN ('policy', 'dep_grant') AND id = 'staff-pulse';

UPDATE console_studio_items
   SET body = jsonb_set(body, '{peers}', (body->'peers') - 'staff-pulse')
 WHERE kind = 'policy' AND body->'peers' ? 'staff-pulse';

-- Включённый план не трогаем: его этапы меняет только владелец.
DELETE FROM console_studio_items
 WHERE kind = 'plan' AND NOT coalesce((body->>'enabled')::boolean, false)
   AND jsonb_path_exists(body, '$.steps[*] ? (@.agent == "staff-pulse")')
   AND NOT jsonb_path_exists(body, '$.steps[*] ? (@.agent != "staff-pulse")');

UPDATE console_studio_items
   SET body = jsonb_set(body, '{steps}', (
           SELECT jsonb_agg(step ORDER BY position)
             FROM jsonb_array_elements(body->'steps') WITH ORDINALITY AS s(step, position)
            WHERE step->>'agent' <> 'staff-pulse'))
 WHERE kind = 'plan' AND NOT coalesce((body->>'enabled')::boolean, false)
   AND jsonb_path_exists(body, '$.steps[*] ? (@.agent == "staff-pulse")');

-- Стартовый этап Ирис ссылался на выводы убранного сотрудника. Правленый владельцем текст не меняется.
UPDATE console_studio_items
   SET body = jsonb_set(body, '{steps,0,prompt}',
                        to_jsonb('Проверь очередь по статистике и предложи приоритеты.'::text))
 WHERE kind = 'plan' AND id = 'morning'
   AND NOT coalesce((body->>'enabled')::boolean, false)
   AND body#>>'{steps,0,prompt}' = 'Проверь выводы диспетчера по статистике и предложи приоритеты.';

DELETE FROM agent_assignments WHERE agent_def_id = 'staff-pulse';
DELETE FROM agent_connectors WHERE agent_def_id = 'staff-pulse';
DELETE FROM agent_defs WHERE agent_def_id = 'staff-pulse';

COMMIT;
