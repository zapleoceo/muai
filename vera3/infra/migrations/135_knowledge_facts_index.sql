-- 135: индекс очереди знаний по времени записи. Только добавляет индекс, идемпотентна.
--
-- Разбор фактов (KNOWLEDGE_FACTS) берёт строки не старше даты начала. Без индекса каждый проход перебирал бы
-- все ждущие строки архива (580 тысяч на 25.12.2026). Сам индекс ничего не включает и нужен только перед включением.
-- Запись в очередь на время построения ждёт, приём событий её не касается.
-- Накат: scripts/apply_migration.sh infra/migrations/135_knowledge_facts_index.sql (после 129).
-- Откат: infra/migrations/rollback/135_knowledge_facts_index.down.sql при KNOWLEDGE_FACTS=off.

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
CREATE INDEX IF NOT EXISTS ix_knowledge_queue_pending_created ON knowledge_queue (created_at)
    WHERE status = 'pending';
COMMIT;
