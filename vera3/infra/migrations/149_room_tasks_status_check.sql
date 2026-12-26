-- 149: статус карточки — одно из пяти значений (vera_shared/room/task_status.py).
--
-- Раньше набор держал только код. На проде 26.12.2026 других значений нет.
-- Сверка перед накатом, должно быть 0:
--   SELECT count(*) FROM room_tasks WHERE status NOT IN ('open','in_progress','blocked','done','cancelled');
-- NOT VALID берёт короткий замок без чтения таблицы. Проверка старых строк идёт отдельной командой
-- и запись не блокирует. Найдёт лишнее значение — накат остановится, данные не меняются.
-- Идемпотентна. Код от неё не зависит. Откат: infra/migrations/rollback/149_room_tasks_status_check.down.sql.
-- breaks-previous-ok: прошлая версия кода пишет только эти пять значений

\set ON_ERROR_STOP on
SET lock_timeout = '5s';

BEGIN;
ALTER TABLE room_tasks DROP CONSTRAINT IF EXISTS ck_room_tasks_status;
ALTER TABLE room_tasks ADD CONSTRAINT ck_room_tasks_status
    CHECK (status IN ('open', 'in_progress', 'blocked', 'done', 'cancelled')) NOT VALID;
COMMIT;

ALTER TABLE room_tasks VALIDATE CONSTRAINT ck_room_tasks_status;
