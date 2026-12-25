-- 141: индексы живой части реестра исполнителей (Пульт, этап 6: подбор читает реестр
-- один раз за проход и только живых).
--
-- Реестр office_executors и office_access_results только растёт (записи не удаляются):
-- каждый экземпляр аренды остаётся строкой навсегда. Подбор исполнителя
-- (registry_repo.pick_executors, access_repo.proven_results) берёт только живых:
--   * срок готовности не истёк — office_executors.ready_until > now
--     → ix_office_executors_ready_until. Старый ix_office_executors_ready (status,
--     ready_until) не подходит: условие по статусу — неравенство (status <> 'disabled'),
--     и по ведущей колонке индекс не сужается;
--   * неистёкший результат проверки доступа комнаты — room = $1 AND expires_at > now
--     → ix_office_access_results_live. Первичный ключ (room, instance_id, project_key)
--     сужает только по комнате, то есть читает все результаты всех старых экземпляров.
-- Те же индексы описаны в ORM (models_office_registry.py, models_office_access.py).
--
-- CONCURRENTLY: чтение и запись в реестр не блокируются, но построение ждёт открытые транзакции,
-- поэтому lock_timeout 5 минут: короткий оборвал бы его и оставил INVALID-индекс. Вне транзакции, поэтому без BEGIN;
-- прерванный накат оставит INVALID-индекс — apply_migration.sh это ловит и не пишет учёт.
-- Только добавляет; данные не меняются и не удаляются. Идемпотентна (IF NOT EXISTS).
-- Накат: scripts/apply_migration.sh infra/migrations/141_office_registry_live_indexes.sql
-- (до или после выкладки кода — код от индексов не зависит, без них только медленнее).
-- Откат: infra/migrations/rollback/141_office_registry_live_indexes.down.sql.

\set ON_ERROR_STOP on
SET lock_timeout = '5min';
SET statement_timeout = 0;

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_office_executors_ready_until
  ON office_executors (ready_until);

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_office_access_results_live
  ON office_access_results (room, expires_at);
