-- Открыть карточки с любой отметкой и их связанные записи.
-- breaks-previous-ok: набор столбцов и права роли прежние
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE OR REPLACE VIEW office_ro.tasks WITH (security_barrier = true) AS
    SELECT room, task_id, title, project, status, priority, created_by, responsible, lease_holder, holder_session,
           holder_account, holder_instance, lease_until, fencing_token, next_action, note, refs, steps, depends_on,
           auto_pickup, waiting_reason, waiting_until, waiting_decision_owner, estimate_hours, last_progress_at,
           last_progress_text, plan_start, plan_end, created_at, updated_at
      FROM public.room_tasks;

CREATE OR REPLACE VIEW office_ro.task_events WITH (security_barrier = true) AS
    SELECT e.id, e.room, e.task_id, e.at, e.kind, e.agent, e.session, e.account, e.fencing_token, e.text, e.data
      FROM public.room_task_events e
      JOIN public.room_tasks t ON t.room = e.room AND t.task_id = e.task_id;

CREATE OR REPLACE VIEW office_ro.broker_runs WITH (security_barrier = true) AS
    SELECT r.key, r.room, r.task_id, r.principal, r.holder_instance, r.fencing, r.run_id, r.state, r.request,
           r.context, r.checks, r.unclear_since, r.unclear_reason, r.started_at, r.updated_at, r.finished_at
      FROM public.office_broker_runs r
      JOIN public.room_tasks t ON t.room = r.room AND t.task_id = r.task_id;

CREATE OR REPLACE VIEW office_ro.task_dispatch WITH (security_barrier = true) AS
    SELECT d.room, d.task_id, d.offer_epoch, d.updated_at
      FROM public.office_task_dispatch d
      JOIN public.room_tasks t ON t.room = d.room AND t.task_id = d.task_id;

INSERT INTO schema_migrations (version, note)
VALUES ('168_office_ro_task_visibility', 'Все карточки в представлениях Офиса')
ON CONFLICT (version) DO NOTHING;
COMMIT;
