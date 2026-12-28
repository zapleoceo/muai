-- Откат 152, после возврата прежнего кода. Разделы, записи, версии и журнал удаляются без возможности вернуть:
-- перед откатом нужна копия четырёх таблиц wiki_*. Остальное Wiki (knowledge_facts, relationships) не затрагивается.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
DROP TABLE IF EXISTS wiki_journal;
DROP TABLE IF EXISTS wiki_note_versions;
DROP TABLE IF EXISTS wiki_notes;
DROP TABLE IF EXISTS wiki_sections;
DELETE FROM schema_migrations WHERE version = '152_wiki_notes';
COMMIT;
