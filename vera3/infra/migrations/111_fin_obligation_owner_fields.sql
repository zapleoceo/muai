-- 111: правки владельца на самом обязательстве (F7, второй PR; требование DOT перед боевым переносом).
--
-- owner_fields — какие поля обязательства владелец поправил и когда:
--   {"title": {"at": "…"}, "remaining_amount": {"at": "…", "value": "…", "paid": "…"}, …}
-- Повторный перенос, пересчёт плана и закрытие платежа их не затирают: перенос не
-- перезаписывает существующие строки, пересчёт берёт правило и остаток из обязательства,
-- а остаток после правки владельца считается от его значения (value) минус оплаты
-- после правки (оплачено сейчас − paid). Откат партии такие обязательства не удаляет.
--
-- Только добавляет колонку со значением по умолчанию '{}': существующие строки не меняются.
-- Идемпотентна. Накат: scripts/apply_migration.sh infra/migrations/111_fin_obligation_owner_fields.sql
-- Откат: infra/migrations/rollback/111_fin_obligation_owner_fields.down.sql (без потерь).

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE fin_obligations ADD COLUMN IF NOT EXISTS owner_fields JSONB NOT NULL DEFAULT '{}'::jsonb;

COMMIT;
