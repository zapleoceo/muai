-- 145: агент за хабом — тот же агент (Пульт, этап 3). Прежние записи комнаты `hub/X` получают имя X.
--
-- Раньше хаб подписывал агента `hub/X`. Новый код пишет X, и старая запись была бы чужой: автор мог бы проверить
-- сам себя, письма и передача не дошли бы, прежний вход дал бы отказ. Текст записей и message_id не меняются.
-- Служебные имена (`_SYSTEM` в vera_mcp/hub_delegate.py) остаются как есть: `hub/owner` не становится владельцем.
--
-- Курсор (agent, room, consumer), который есть у обоих имён, сливается в один: он встаёт перед первым сообщением,
-- которое своё имя ещё не прочло, иначе на больший из двух. Лучше показать прочитанное ещё раз, чем потерять письмо.
-- Курсор только у одного из имён переходит как есть. Письма другому имени старше него непрочитанными не станут:
-- считать отсутствующий курсор нулём значило бы вернуть всю переписку.
-- Одну сессию у обоих имён оставляем той регистрации, что входила последней: вторая живёт без имени сессии.
--
-- Идемпотентна. Выкладка накатывает её до замены контейнеров, и прежний mcp ещё может записать `hub/X`. Поэтому после
-- выкладки выполнить проверку из docs/mcp-hub.md («Агент за хабом в комнате и памяти Веры»): она смотрит все столбцы.
-- Не везде 0 — выполнить этот файл через psql ещё раз.
-- Откат: infra/migrations/rollback/145_hub_agent_names.down.sql (только учёт: имена обратно не разделить).
-- destructive-ok: удаляется только курсор hub/X, чьё значение уже перенесено в курсор X

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

-- Имя агента без `hub/`. Временная функция живёт до конца соединения.
CREATE OR REPLACE FUNCTION pg_temp.plain(name text) RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN name ~ '^hub/[a-z][a-z0-9_-]{1,31}$' AND substr(name, 5) NOT IN (
        'hub', 'owner', 'dima', 'vera', 'office-qa', 'office_dashboard', 'office-dashboard', 'office_pm', 'sim',
        'watchdog', 'intake', 'memory-judge', 'knowledge-facts', 'veranda_bot', 'unknown')
    THEN substr(name, 5) ELSE name END
$$;

-- Имена агентов в данных события: автор и проверяющий ОТК, участники передачи, ответственный.
CREATE OR REPLACE FUNCTION pg_temp.plain_fields(data jsonb) RETURNS jsonb LANGUAGE sql IMMUTABLE AS $$
    SELECT data || coalesce(jsonb_object_agg(f.key, pg_temp.plain(f.value #>> '{}')), '{}')
    FROM jsonb_each(data) AS f
    WHERE jsonb_typeof(f.value) = 'string' AND f.key IN (
        'developer', 'reviewer', 'reviewed_by', 'recipient', 'to', 'from', 'by', 'holder', 'previous_holder',
        'responsible', 'assigned_to', 'asked_by', 'decision_owner')
$$;

-- Курсоры первыми: им нужны прежние имена в сообщениях.
UPDATE room_cursors AS own
SET last_message_id = coalesce((
        SELECT min(m.id) - 1 FROM room_messages m
        WHERE m.room = own.room AND (
            (m.id > own.last_message_id AND (m.to_agent = own.agent OR m.to_agent IN (
                SELECT f.from_session FROM room_messages f WHERE f.room = own.room AND f.from_agent = own.agent)))
            OR (m.id > hub.last_message_id AND (m.to_agent = hub.agent OR m.to_agent IN (
                SELECT f.from_session FROM room_messages f WHERE f.room = hub.room AND f.from_agent = hub.agent))))
        ), greatest(own.last_message_id, hub.last_message_id)),
    updated_at = greatest(own.updated_at, hub.updated_at)
FROM room_cursors AS hub
WHERE hub.agent LIKE 'hub/%' AND own.agent <> hub.agent AND own.agent = pg_temp.plain(hub.agent)
  AND hub.room = own.room AND hub.consumer = own.consumer;

DELETE FROM room_cursors AS hub
USING room_cursors AS own
WHERE hub.agent LIKE 'hub/%' AND own.agent <> hub.agent AND own.agent = pg_temp.plain(hub.agent)
  AND hub.room = own.room AND hub.consumer = own.consumer;

UPDATE room_cursors SET agent = pg_temp.plain(agent) WHERE agent LIKE 'hub/%';

UPDATE room_lease_instances AS i
SET client_info = i.client_info - 'session' - '_recovery'
FROM (
    SELECT instance_id,
           row_number() OVER same AS place,
           bool_or(principal <> pg_temp.plain(principal)) OVER (
               PARTITION BY pg_temp.plain(principal), lower(client_info ->> 'session')) AS from_hub
    FROM room_lease_instances
    WHERE coalesce(client_info ->> 'session', '') <> ''
    WINDOW same AS (PARTITION BY pg_temp.plain(principal), lower(client_info ->> 'session')
                    ORDER BY last_seen_at DESC, instance_id)
) AS twin
WHERE twin.instance_id = i.instance_id AND twin.from_hub AND twin.place > 1;

UPDATE room_lease_instances SET principal = pg_temp.plain(principal) WHERE principal LIKE 'hub/%';
UPDATE office_executors SET principal = pg_temp.plain(principal) WHERE principal LIKE 'hub/%';

UPDATE room_messages SET from_agent = pg_temp.plain(from_agent), to_agent = pg_temp.plain(to_agent)
WHERE from_agent LIKE 'hub/%' OR to_agent LIKE 'hub/%';

UPDATE room_tasks
SET created_by = pg_temp.plain(created_by), lease_holder = pg_temp.plain(lease_holder), owner = pg_temp.plain(owner),
    pending_handoff_to = pg_temp.plain(pending_handoff_to), responsible = pg_temp.plain(responsible),
    waiting_decision_owner = pg_temp.plain(waiting_decision_owner)
WHERE created_by LIKE 'hub/%' OR lease_holder LIKE 'hub/%' OR owner LIKE 'hub/%' OR pending_handoff_to LIKE 'hub/%'
   OR responsible LIKE 'hub/%' OR waiting_decision_owner LIKE 'hub/%';

UPDATE room_task_events SET agent = pg_temp.plain(agent) WHERE agent LIKE 'hub/%';
UPDATE room_task_events
SET data = pg_temp.plain_fields(data)
    || CASE jsonb_typeof(data -> 'before') WHEN 'object'
       THEN jsonb_build_object('before', pg_temp.plain_fields(data -> 'before')) ELSE '{}' END
    || CASE jsonb_typeof(data -> 'after') WHEN 'object'
       THEN jsonb_build_object('after', pg_temp.plain_fields(data -> 'after')) ELSE '{}' END
WHERE jsonb_typeof(data) = 'object' AND data::text LIKE '%"hub/%';

UPDATE room_task_questions SET asked_by = pg_temp.plain(asked_by), ack_by = pg_temp.plain(ack_by)
WHERE asked_by LIKE 'hub/%' OR ack_by LIKE 'hub/%';
UPDATE room_task_answers SET answered_by = pg_temp.plain(answered_by) WHERE answered_by LIKE 'hub/%';
UPDATE office_discipline_log SET holder = pg_temp.plain(holder), target = pg_temp.plain(target)
WHERE holder LIKE 'hub/%' OR target LIKE 'hub/%';

COMMIT;
