-- Откат 127 (строки ИИ-департамента).
--   1. docker stop vera3-dashboard
--   2. docker exec -i vera3-postgres psql -U vera -d vera < infra/migrations/rollback/127_department_runs.down.sql
--   3. запустить прежнюю версию dashboard
-- Запрет записи в старое хранилище снимается этим же файлом, поэтому прежняя версия запускается только после него.
-- Без потерь: события агентов, память, отпечатки и позиции слушателя возвращаются документами в
-- console_studio_items, где их читает прежний код. События серверных ролей (details.role) он исполнять не умеет,
-- они остаются только в таблицах. Таблицы со строками переезжают в схему rollback_127, пустые удаляются.
-- Если rollback_127 уже хранит прошлый откат — стоп: сначала разобрать его.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
SELECT pg_advisory_xact_lock(24298469670013263);  -- studio_team/repo.LOCK_KEY
LOCK TABLE public.console_studio_items IN SHARE ROW EXCLUSIVE MODE;

DROP TRIGGER IF EXISTS department_old_store_closed ON public.console_studio_items;
DROP FUNCTION IF EXISTS public.department_old_store_closed();

INSERT INTO public.console_studio_items (kind, id, body)
SELECT 'dep_event', r.id,
       r.details || jsonb_strip_nulls(jsonb_build_object(
           'answer', r.answer, 'error', r.error, 'agent', r.agent,
           'started_at', to_char(r.started_at, 'YYYY-MM-DD"T"HH24:MI:SS') || '+00:00'))
       || jsonb_build_object(
           'id', r.id, 'source', r.source, 'kind', r.kind, 'external_id', r.external_id, 'duty', r.duty,
           'priority', r.priority, 'digest', r.digest, 'data', r.data, 'actions', r.actions,
           'state', r.state,
           'created', to_char(r.created_at, 'YYYY-MM-DD"T"HH24:MI:SS.US') || '+00:00',
           'at', to_char(r.updated_at, 'YYYY-MM-DD"T"HH24:MI:SS') || '+00:00',
           'jobs', COALESCE((SELECT jsonb_agg(c.job_id ORDER BY c.n) FROM public.department_calls c
                             WHERE c.run_id = r.id AND c.job_id IS NOT NULL), '[]'),
           'trace', COALESCE((SELECT jsonb_agg(jsonb_build_object(
                                  'at', to_char(s.at, 'YYYY-MM-DD"T"HH24:MI:SS') || '+00:00',
                                  'stage', s.stage, 'message', s.message) ORDER BY s.n)
                              FROM public.department_steps s WHERE s.run_id = r.id), '[]'))
FROM public.department_runs r
WHERE r.details->>'role' IS NULL
ON CONFLICT (kind, id) DO UPDATE SET body = EXCLUDED.body;

INSERT INTO public.console_studio_items (kind, id, body)
SELECT 'dep_memory', id, jsonb_build_object('id', id, 'answer', answer,
       'at', to_char(updated_at, 'YYYY-MM-DD"T"HH24:MI:SS') || '+00:00')
FROM public.department_memory
UNION ALL
SELECT 'dep_prefetch', id, jsonb_build_object('id', id, 'digest', digest, 'event', run_id,
       'at', to_char(updated_at, 'YYYY-MM-DD"T"HH24:MI:SS') || '+00:00')
FROM public.department_prefetch
UNION ALL
SELECT 'dep_cursor', id, jsonb_strip_nulls(jsonb_build_object(
       'id', id, 'last', last, 'high', high, 'after', after, 'wait', wait))
FROM public.department_cursors
ON CONFLICT (kind, id) DO UPDATE SET body = EXCLUDED.body;

DO $$
DECLARE
    tables text[] := ARRAY['department_calls', 'department_steps', 'department_runs', 'department_memory',
                           'department_prefetch', 'department_cursors'];
    t text;
    has_rows boolean := false;
    found boolean;
BEGIN
    FOREACH t IN ARRAY tables LOOP
        EXECUTE format('SELECT EXISTS (SELECT 1 FROM public.%I)', t) INTO found;
        has_rows := has_rows OR found;
    END LOOP;
    IF has_rows THEN
        CREATE SCHEMA IF NOT EXISTS rollback_127;
        FOREACH t IN ARRAY tables LOOP
            IF to_regclass('rollback_127.' || t) IS NOT NULL THEN
                RAISE EXCEPTION 'rollback_127.% уже есть: разберите прошлый откат', t;
            END IF;
            EXECUTE format('ALTER TABLE public.%I SET SCHEMA rollback_127', t);
        END LOOP;
        RAISE NOTICE '127: таблицы с данными перенесены в rollback_127';
    ELSE
        FOREACH t IN ARRAY tables LOOP
            EXECUTE format('DROP TABLE public.%I', t);
        END LOOP;
    END IF;
    IF to_regclass('public.schema_migrations') IS NOT NULL THEN
        DELETE FROM schema_migrations WHERE version = '127_department_runs';
    END IF;
END $$;

COMMIT;
