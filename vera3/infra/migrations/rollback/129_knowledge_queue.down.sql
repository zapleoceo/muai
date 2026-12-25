-- Откат 129. Сначала KNOWLEDGE_QUEUE=off и пересоздание brain-triage: иначе проход очереди будет писать ошибки в лог.
-- Таблицы производные: очередь и состояние строятся из events заново. Сами события откат не меняет.
-- С этапа 3 в knowledge_facts появятся факты: тогда перед откатом нужна их копия.
-- Вместе с таблицами уходит и 150: после повторного наката 129 её надо накатить снова.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
DROP TRIGGER IF EXISTS knowledge_event_added ON events;
DROP TRIGGER IF EXISTS knowledge_event_changed ON events;
DROP TRIGGER IF EXISTS knowledge_event_removed ON events;
DROP FUNCTION IF EXISTS knowledge_change_enqueue();
DROP SEQUENCE IF EXISTS knowledge_change_losses;
DROP TABLE IF EXISTS knowledge_fact_runs;
DROP TABLE IF EXISTS knowledge_facts;
DROP TABLE IF EXISTS knowledge_changes;
DROP TABLE IF EXISTS knowledge_cursors;
DROP TABLE IF EXISTS knowledge_queue;
DROP TABLE IF EXISTS knowledge_events;
DELETE FROM schema_migrations WHERE version IN ('129_knowledge_queue', '150_knowledge_facts_pass');
COMMIT;
