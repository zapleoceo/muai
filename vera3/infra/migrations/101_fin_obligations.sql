-- 101: обязательства и план платежей (Офис с нуля, T1 §17.2, часть F7).
--
-- «Я должен» (i_owe) и «Мне должны» (owed_to_me): обязательство с условиями и
-- правилом повторения, его основания (события Веры) и план платежей, который
-- из правила строит vera_shared.finance.plan_rules. Экраны — отдельным PR.
--
-- Только добавляет пустые таблицы: KV и таблицы 094/095 не трогаются, чтение
-- Финансов остаётся на KV. Наполнение из нынешнего календаря — отдельный
-- перенос (dashboard.console.finance.obligations_import), по умолчанию dry-run.
-- Идемпотентна: повторный накат ничего не меняет.
--
-- Личный контур: scope_ref — provider_ref счёта из
-- vera_shared.finance.scope.confirmed_refs или manual:self (ручные записи
-- владельца с payer = account_owner = self). Чтение — только по списку.
--
-- Накат: scripts/apply_migration.sh infra/migrations/101_fin_obligations.sql
-- Откат: infra/migrations/rollback/101_fin_obligations.down.sql — пустые
-- таблицы удаляются, с данными переносятся в схему rollback_101 (без потерь).

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

-- Контрагент: человек, заказчик, сервис, сотрудник.
CREATE TABLE IF NOT EXISTS fin_parties (
    id          BIGSERIAL    PRIMARY KEY,
    name        VARCHAR(160) NOT NULL,
    entity_id   BIGINT,                                -- сущность Веры, если известна
    kind        VARCHAR(16)  NOT NULL DEFAULT 'other'
                CHECK (kind IN ('person', 'client', 'service', 'employee', 'other')),
    created_at  TIMESTAMP    NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),
    updated_at  TIMESTAMP    NOT NULL DEFAULT (now() AT TIME ZONE 'UTC')
);

CREATE TABLE IF NOT EXISTS fin_obligations (
    id               BIGSERIAL    PRIMARY KEY,
    party_id         BIGINT       REFERENCES fin_parties(id),
    direction        VARCHAR(12)  NOT NULL CHECK (direction IN ('i_owe', 'owed_to_me')),
    kind             VARCHAR(16)  NOT NULL
                     CHECK (kind IN ('debt', 'subscription', 'salary', 'project', 'bill', 'compensation', 'other')),
    title            TEXT         NOT NULL,
    currency         VARCHAR(8)   NOT NULL,
    total_amount     NUMERIC(38, 8),                    -- NULL — бессрочное (подписка, зарплата)
    remaining_amount NUMERIC(38, 8),                    -- total − оплачено; пересчитывает mark_paid
    terms            TEXT,                              -- условия словами, как договорились
    schedule         JSONB,                             -- правило: period once|monthly, day, amount, start, until
    status           VARCHAR(8)   NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'closed')),
    source           VARCHAR(12)  NOT NULL CHECK (source IN ('agent', 'owner', 'bank_rule', 'migration')),
    confidence       REAL,
    scope_ref        VARCHAR(200) NOT NULL,             -- provider_ref личного счёта | manual:self
    origin_ref       VARCHAR(200),                      -- ledger:<id> | calendar:<ключ>: повтор переноса не дублирует
    import_batch     VARCHAR(40),                       -- партия переноса: точный откат одной партии
    created_at       TIMESTAMP    NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),
    updated_at       TIMESTAMP    NOT NULL DEFAULT (now() AT TIME ZONE 'UTC')
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_fin_obligations_origin ON fin_obligations (origin_ref) WHERE origin_ref IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_fin_obligations_direction ON fin_obligations (direction, status);
CREATE INDEX IF NOT EXISTS ix_fin_obligations_batch ON fin_obligations (import_batch) WHERE import_batch IS NOT NULL;

-- Основание: выдержка из переписки или документа (событие Веры).
CREATE TABLE IF NOT EXISTS fin_obligation_sources (
    obligation_id BIGINT    NOT NULL REFERENCES fin_obligations(id) ON DELETE CASCADE,
    event_id      BIGINT    NOT NULL,
    excerpt       TEXT,
    created_at    TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),
    PRIMARY KEY (obligation_id, event_id)
);

-- План платежей. Срок — либо дата (due_on), либо «крайний срок …» текстом
-- (due_text) с датой due_latest для сортировки: плавающие стоят в ленте по
-- крайнему сроку. slot — место в правиле (once | ГГГГ-ММ): одно место — одна строка.
-- generated_by = owner — правка владельца, пересчёт её не трогает.
-- tx_id без внешнего ключа: откат 101 не должен оставлять зависимостей у fin_transactions.
CREATE TABLE IF NOT EXISTS fin_plan_items (
    id                 BIGSERIAL    PRIMARY KEY,
    obligation_id      BIGINT       NOT NULL REFERENCES fin_obligations(id) ON DELETE CASCADE,
    slot               VARCHAR(16)  NOT NULL,
    direction          VARCHAR(12)  NOT NULL CHECK (direction IN ('i_owe', 'owed_to_me')),
    due_on             DATE,
    due_text           TEXT,
    due_latest         DATE,
    amount             NUMERIC(38, 8),
    amount_is_estimate BOOLEAN      NOT NULL DEFAULT false,
    currency           VARCHAR(8)   NOT NULL,
    status             VARCHAR(12)  NOT NULL DEFAULT 'planned'
                       CHECK (status IN ('planned', 'due', 'paid', 'partly_paid', 'overdue', 'cancelled')),
    tx_id              BIGINT,
    paid_amount        NUMERIC(38, 8),
    generated_by       VARCHAR(12)  NOT NULL CHECK (generated_by IN ('rule', 'owner', 'agent', 'migration')),
    generated_at       TIMESTAMP    NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),
    updated_at         TIMESTAMP    NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),
    CONSTRAINT fin_plan_items_slot_key UNIQUE (obligation_id, slot),
    CONSTRAINT fin_plan_items_due_one CHECK ((due_on IS NULL) <> (due_text IS NULL)),
    CONSTRAINT fin_plan_items_due_sort CHECK (due_on IS NOT NULL OR due_latest IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS ix_fin_plan_items_feed ON fin_plan_items ((coalesce(due_on, due_latest)), id)
    WHERE status IN ('planned', 'due', 'overdue', 'partly_paid');
CREATE INDEX IF NOT EXISTS ix_fin_plan_items_tx ON fin_plan_items (tx_id) WHERE tx_id IS NOT NULL;

COMMIT;
