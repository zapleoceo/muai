-- Откат 135. Сначала KNOWLEDGE_FACTS=off: разбор работает и без индекса, но каждый проход читает всю очередь.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
DROP INDEX IF EXISTS ix_knowledge_queue_pending_created;
DELETE FROM schema_migrations WHERE version = '135_knowledge_facts_index';
COMMIT;
