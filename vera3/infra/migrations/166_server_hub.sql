-- 166: чтение служебных таблиц Офиса и коннектор хаба `vera/server` (docs/server-hub.md).
--   vera_office_ro — роль без пароля: по сети не входит, служба хоста vera3-ops открывает её внутри контейнера базы.
--   office_ro      — схема представлений: только нужные столбцы, без личных карточек (personal), писем, переписки,
--                    финансов, секретов и токенов. Таблиц роль не видит.
-- Представления держат свои столбцы: миграция, которая их удаляет или меняет тип, сначала пересоздаёт представление.
-- breaks-previous-ok: прежний код новую роль, схему и строку коннектора не читает
--
-- Накат: scripts/apply_migration.sh infra/migrations/166_server_hub.sql ДО выкладки кода.
-- Откат: infra/migrations/rollback/166_server_hub.down.sql.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'vera_office_ro') THEN
        CREATE ROLE vera_office_ro LOGIN;
    END IF;
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO vera_office_ro', current_database());
END
$$;
ALTER ROLE vera_office_ro NOSUPERUSER NOINHERIT NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 4;
ALTER ROLE vera_office_ro SET default_transaction_read_only = on;
ALTER ROLE vera_office_ro SET statement_timeout = '15s';
ALTER ROLE vera_office_ro SET search_path = office_ro, pg_catalog;

CREATE SCHEMA IF NOT EXISTS office_ro;

-- security_barrier: условие «не личное» выполняется раньше любой функции из запроса агента.
CREATE OR REPLACE VIEW office_ro.tasks WITH (security_barrier = true) AS
    SELECT room, task_id, title, project, status, priority, created_by, responsible, lease_holder, holder_session,
           holder_account, holder_instance, lease_until, fencing_token, next_action, note, refs, steps, depends_on,
           auto_pickup, waiting_reason, waiting_until, waiting_decision_owner, estimate_hours, last_progress_at,
           last_progress_text, plan_start, plan_end, created_at, updated_at
      FROM public.room_tasks WHERE personal IS FALSE;

CREATE OR REPLACE VIEW office_ro.task_events WITH (security_barrier = true) AS
    SELECT e.id, e.room, e.task_id, e.at, e.kind, e.agent, e.session, e.account, e.fencing_token, e.text, e.data
      FROM public.room_task_events e
      JOIN public.room_tasks t ON t.room = e.room AND t.task_id = e.task_id AND t.personal IS FALSE;

CREATE OR REPLACE VIEW office_ro.broker_runs WITH (security_barrier = true) AS
    SELECT r.key, r.room, r.task_id, r.principal, r.holder_instance, r.fencing, r.run_id, r.state, r.request,
           r.context, r.checks, r.unclear_since, r.unclear_reason, r.started_at, r.updated_at, r.finished_at
      FROM public.office_broker_runs r
      JOIN public.room_tasks t ON t.room = r.room AND t.task_id = r.task_id AND t.personal IS FALSE;

CREATE OR REPLACE VIEW office_ro.task_dispatch WITH (security_barrier = true) AS
    SELECT d.room, d.task_id, d.offer_epoch, d.updated_at
      FROM public.office_task_dispatch d
      JOIN public.room_tasks t ON t.room = d.room AND t.task_id = d.task_id AND t.personal IS FALSE;

CREATE OR REPLACE VIEW office_ro.executors AS
    SELECT executor_id, principal, runtime, machine, status, projects_available, max_parallel, capabilities, tier,
           quota_state, quota_reset_at, paused_until, ready_until, last_seen_at, created_at, model
      FROM public.office_executors;
CREATE OR REPLACE VIEW office_ro.executor_events AS
    SELECT id, executor_id, at, kind FROM public.office_executor_events;
CREATE OR REPLACE VIEW office_ro.guards AS
    SELECT guard_key, mode, version, changed_by, reason, updated_at FROM public.office_guards;

CREATE OR REPLACE VIEW office_ro.hub_calls AS
    SELECT id, agent, method, tool, project, upstream, status, duration_ms, error, created_at FROM public.hub_calls;
CREATE OR REPLACE VIEW office_ro.hub_upstreams AS
    SELECT id, project, slug, title, transport, enabled, health, health_error, health_at, last_ok_at, tool_count,
           timeout_s, max_concurrency, updated_at FROM public.hub_upstreams;
CREATE OR REPLACE VIEW office_ro.hub_agents AS
    SELECT id, name, allow, enabled, tools_mode, created_at, last_seen_at FROM public.hub_agents;
CREATE OR REPLACE VIEW office_ro.migrations AS
    SELECT version, applied_at, note FROM public.schema_migrations;

GRANT USAGE ON SCHEMA office_ro TO vera_office_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA office_ro TO vera_office_ro;

INSERT INTO hub_upstreams (project, slug, title, transport, command, auth_kind, summary, timeout_s, cache_ttl_s)
VALUES ('vera', 'server', 'Сервер', 'stdio', '["python", "-m", "vera_hub.server_mcp"]', 'none',
        'Версии, контейнеры, журналы, таблицы Офиса; выкладка, перезапуск и откат', 60, 0)
ON CONFLICT (project, slug) DO NOTHING;

INSERT INTO schema_migrations (version, note)
VALUES ('166_server_hub', 'роль vera_office_ro, представления office_ro, коннектор vera/server')
ON CONFLICT (version) DO NOTHING;
COMMIT;
