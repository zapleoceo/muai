-- Migration 144: сводка закрытий для владельца (docs/owner-mail.md).
--
-- У office_notice новые состояния:
--   digest — ждёт утренней сводки;
--   queued — сообщение записано в исходящие, mail_key указывает на него;
--   closed — отправлять не будем, причина в reason.
-- Накопленное до новых правил закрывается с причиной и не рассылается. Граница: первый запуск нового
-- бота (он записал его сам), а если бота ещё не было, момент наката. Поэтому закрытия, случившиеся
-- между выкладкой кода и этой миграцией, в любом порядке остаются в очереди.
-- Старый код с новыми состояниями работает: он берёт только ready с разрешением.
-- Накат: scripts/apply_migration.sh infra/migrations/144_office_notice_digest.sql, до или после кода.
-- Откат: infra/migrations/rollback/144_office_notice_digest.down.sql.

-- breaks-previous-ok: список состояний только расширяется, прошлый код пишет и читает прежние значения

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE office_notice ADD COLUMN IF NOT EXISTS mail_key text;
ALTER TABLE office_notice ADD COLUMN IF NOT EXISTS reason text;
ALTER TABLE office_notice DROP CONSTRAINT IF EXISTS office_notice_state_check;
ALTER TABLE office_notice ADD CONSTRAINT office_notice_state_check CHECK (
    state IN ('pending','ready','sending','sent','unknown','rejected','digest','queued','closed'));

CREATE OR REPLACE FUNCTION office_notice_on_done() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.room = 'main' AND NEW.kind = 'done' AND NEW.task_id NOT LIKE 'help-%'
       AND NOT (COALESCE(NEW.data, '{}'::jsonb) ?| ARRAY['receipt_id','attestation_event_id'])
       AND EXISTS (SELECT 1 FROM room_tasks t WHERE t.room=NEW.room AND t.task_id=NEW.task_id
                   AND NOT EXISTS (
                     SELECT 1 FROM jsonb_array_elements(COALESCE(t.refs,'[]'::jsonb)) r
                     WHERE r->>'kind' IN ('voice_event','voice_command')))
       AND NOT EXISTS (SELECT 1 FROM voice_command_queue v WHERE v.task_id=NEW.task_id)
    THEN
        INSERT INTO office_notice(event_id,task_id) VALUES (NEW.id,NEW.task_id)
            ON CONFLICT (task_id) DO UPDATE SET event_id=EXCLUDED.event_id,
                state='pending',body=NULL,permit_until=NULL,reason=NULL
                WHERE office_notice.state IN ('pending','ready','rejected','digest','closed')
                  AND office_notice.event_id < EXCLUDED.event_id;
    END IF;
    RETURN NEW;
END $$;

UPDATE office_notice n SET state='closed', body=NULL, permit_until=NULL,
       reason='Накопилось до правил отправки от 25.12.2026, владельцу не отправлялось'
  FROM room_task_events e
 WHERE e.id=n.event_id AND n.state='pending'
   AND e.at < COALESCE((SELECT (s.body->>'at')::timestamp FROM console_studio_items s
                         WHERE s.kind='owner_mail_mark' AND s.id='started'), now() AT TIME ZONE 'UTC');
COMMIT;
