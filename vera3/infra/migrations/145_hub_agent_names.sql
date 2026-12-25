-- 145: агент за хабом — тот же агент (Пульт, этап 3). Прежние записи комнаты `hub/X` получают имя X.
--
-- Раньше хаб подписывал агента `hub/X`. Новый код пишет X, и старая запись была бы чужой: автор мог бы проверить
-- сам себя, письма и передача не дошли бы, прежний вход дал бы отказ. Текст записей и message_id не меняются.
--
-- Курсор (agent, room, consumer), который есть у обоих имён, сливается в один: он встаёт перед первым сообщением,
-- которое своё имя ещё не прочло, иначе на больший из двух. Лучше показать прочитанное ещё раз, чем потерять письмо.
-- Одну сессию у обоих имён оставляем той регистрации, что входила последней: вторая живёт без имени сессии.
--
-- Идемпотентна. Выкладка накатывает её до замены контейнеров, и прежний mcp ещё может записать `hub/X`. Поэтому после
-- выкладки проверить, что `SELECT count(*) FROM room_messages WHERE from_agent LIKE 'hub/%'` даёт 0,
-- иначе выполнить этот файл через psql ещё раз.
-- Откат: infra/migrations/rollback/145_hub_agent_names.down.sql (только учёт: имена обратно не разделить).
-- destructive-ok: удаляется только курсор hub/X, чьё значение уже перенесено в курсор X

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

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
WHERE hub.agent = 'hub/' || own.agent AND hub.agent ~ '^hub/[a-z][a-z0-9_-]{1,31}$'
  AND hub.room = own.room AND hub.consumer = own.consumer;

DELETE FROM room_cursors AS hub
USING room_cursors AS own
WHERE hub.agent = 'hub/' || own.agent AND hub.agent ~ '^hub/[a-z][a-z0-9_-]{1,31}$'
  AND hub.room = own.room AND hub.consumer = own.consumer;

UPDATE room_cursors SET agent = substr(agent, 5) WHERE agent ~ '^hub/[a-z][a-z0-9_-]{1,31}$';

UPDATE room_lease_instances AS i
SET client_info = i.client_info - 'session' - '_recovery'
FROM (
    SELECT instance_id,
           row_number() OVER same AS place,
           bool_or(principal ~ '^hub/[a-z][a-z0-9_-]{1,31}$') OVER (
               PARTITION BY regexp_replace(principal, '^hub/', ''), lower(client_info ->> 'session')) AS from_hub
    FROM room_lease_instances
    WHERE coalesce(client_info ->> 'session', '') <> ''
    WINDOW same AS (PARTITION BY regexp_replace(principal, '^hub/', ''), lower(client_info ->> 'session')
                    ORDER BY last_seen_at DESC, instance_id)
) AS twin
WHERE twin.instance_id = i.instance_id AND twin.from_hub AND twin.place > 1;

UPDATE room_lease_instances SET principal = substr(principal, 5) WHERE principal ~ '^hub/[a-z][a-z0-9_-]{1,31}$';
UPDATE office_executors SET principal = substr(principal, 5) WHERE principal ~ '^hub/[a-z][a-z0-9_-]{1,31}$';

UPDATE room_messages SET from_agent = substr(from_agent, 5) WHERE from_agent ~ '^hub/[a-z][a-z0-9_-]{1,31}$';
UPDATE room_messages SET to_agent = substr(to_agent, 5) WHERE to_agent ~ '^hub/[a-z][a-z0-9_-]{1,31}$';

UPDATE room_tasks SET created_by = substr(created_by, 5) WHERE created_by ~ '^hub/[a-z][a-z0-9_-]{1,31}$';
UPDATE room_tasks SET lease_holder = substr(lease_holder, 5) WHERE lease_holder ~ '^hub/[a-z][a-z0-9_-]{1,31}$';
UPDATE room_tasks SET pending_handoff_to = substr(pending_handoff_to, 5)
WHERE pending_handoff_to ~ '^hub/[a-z][a-z0-9_-]{1,31}$';
UPDATE room_tasks SET responsible = substr(responsible, 5) WHERE responsible ~ '^hub/[a-z][a-z0-9_-]{1,31}$';

UPDATE room_task_events SET agent = substr(agent, 5) WHERE agent ~ '^hub/[a-z][a-z0-9_-]{1,31}$';
-- Автора и проверяющего ОТК берёт из данных события, а не из столбца.
UPDATE room_task_events AS e
SET data = e.data || (
    SELECT jsonb_object_agg(f.key, substr(f.value, 5)) FROM jsonb_each_text(e.data) AS f
    WHERE f.key IN ('developer', 'reviewer', 'reviewed_by', 'recipient', 'to', 'by', 'holder')
      AND f.value ~ '^hub/[a-z][a-z0-9_-]{1,31}$')
WHERE jsonb_typeof(e.data) = 'object' AND EXISTS (
    SELECT 1 FROM jsonb_each_text(CASE jsonb_typeof(e.data) WHEN 'object' THEN e.data ELSE '{}' END) AS f
    WHERE f.key IN ('developer', 'reviewer', 'reviewed_by', 'recipient', 'to', 'by', 'holder')
      AND f.value ~ '^hub/[a-z][a-z0-9_-]{1,31}$');
UPDATE room_task_questions SET asked_by = substr(asked_by, 5) WHERE asked_by ~ '^hub/[a-z][a-z0-9_-]{1,31}$';
UPDATE room_task_questions SET ack_by = substr(ack_by, 5) WHERE ack_by ~ '^hub/[a-z][a-z0-9_-]{1,31}$';
UPDATE room_task_answers SET answered_by = substr(answered_by, 5) WHERE answered_by ~ '^hub/[a-z][a-z0-9_-]{1,31}$';
UPDATE office_discipline_log SET holder = substr(holder, 5) WHERE holder ~ '^hub/[a-z][a-z0-9_-]{1,31}$';
UPDATE office_discipline_log SET target = substr(target, 5) WHERE target ~ '^hub/[a-z][a-z0-9_-]{1,31}$';

COMMIT;
