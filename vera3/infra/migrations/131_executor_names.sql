-- 131: книга имён исполнителей (office/name_book.py). Только добавляет строки, идемпотентна.
--
-- Имя «кто, где: чем занят» собирается из подписи и компьютера, названных при входе. Раньше они жили только
-- в регистрации и пропадали вместе с ней. Здесь сведения нынешних регистраций копируются в console_studio_items
-- (kind = 'executor_name', id = учётка/метка сессии). То, что уже записал новый код, остаётся главнее.
-- Накат: scripts/apply_migration.sh infra/migrations/131_executor_names.sql (после 084, до уборки регистраций).
-- Откат: infra/migrations/rollback/131_executor_names.down.sql (сначала вернуть прежний код).

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

INSERT INTO console_studio_items (kind, id, body)
SELECT DISTINCT ON (ident) 'executor_name', ident, body
FROM (
    SELECT left(lower(i.principal || '/' || (i.client_info ->> 'session')), 128) AS ident,
           jsonb_strip_nulls(jsonb_build_object(
               'label', nullif(i.label, ''),
               'place', coalesce(nullif(e.hardware ->> 'name', ''), nullif(e.machine, '')))) AS body,
           i.last_seen_at
    FROM room_lease_instances i
    LEFT JOIN office_executors e
        ON e.executor_id = i.instance_id AND e.epoch = i.epoch AND e.principal = i.principal
    WHERE coalesce(i.client_info ->> 'session', '') <> ''
) named
WHERE body <> '{}'::jsonb
ORDER BY ident, last_seen_at DESC
ON CONFLICT (kind, id) DO UPDATE SET body = EXCLUDED.body || console_studio_items.body;

COMMIT;
