-- 094: собственные таблицы Финансов (Офис с нуля, T1 §8.1, часть F1).
--
-- Сейчас Финансы живут в общей JSON-таблице console_studio_items (kind
-- finance, finance_balances, finance_mono, finance_mono_month, finance_bybit).
-- Здесь — хранилище с колонками, которое читают график (F3), курсы (F2),
-- FinanceSource (F4) и понимание транзакций (F5) через vera_shared.finance.
-- Наполняет его зеркало из 095 и синхронизация Bybit (сделки, журнал счёта,
-- пополнения, выводы, переводы, конвертации — их в KV нет).
--
-- Реквизиты сюда не попадают: счета и операции идут под теми же хешами, что
-- в KV; секреты остаются в console_secrets. Только добавляет. Идемпотентна.
-- Накат: scripts/apply_migration.sh infra/migrations/094_finance_tables.sql

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS fin_accounts (
    id             BIGSERIAL PRIMARY KEY,
    source         VARCHAR(16)  NOT NULL,          -- mono | bybit | manual
    -- Ключ счёта: у Mono и Bybit — провайдер и область (mono:<счёт>, bybit:<ключ>),
    -- у ручных — как в KV, валюта + имя без учёта регистра (name:<валюта>:<имя>).
    external_hash  VARCHAR(200) NOT NULL UNIQUE,
    provider_ref   VARCHAR(160),                   -- mono:<хеш счёта> | bybit:<хеш ключа>
    owner          VARCHAR(16),                    -- self | mother
    name           VARCHAR(160) NOT NULL,
    currency       VARCHAR(8),
    kind           VARCHAR(16),                    -- card | exchange | manual
    chart_selected BOOLEAN      NOT NULL DEFAULT false,
    chart_color    VARCHAR(16),
    archived       BOOLEAN      NOT NULL DEFAULT false,
    updated_at     TIMESTAMP    NOT NULL DEFAULT (now() AT TIME ZONE 'UTC')
);

-- Остаток на конец дня. amount NULL — остаток дня неизвестен (как null в KV).
CREATE TABLE IF NOT EXISTS fin_balances (
    account_id   BIGINT      NOT NULL REFERENCES fin_accounts(id),
    day          DATE        NOT NULL,
    amount       NUMERIC(38, 8),
    source       VARCHAR(16) NOT NULL,              -- manual | mono | bybit
    estimated    BOOLEAN     NOT NULL DEFAULT false,
    observed_at  TIMESTAMPTZ,
    captured_at  TIMESTAMP   NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),
    kv_ref       VARCHAR(16),                       -- валюта документа finance_balances
    PRIMARY KEY (account_id, day)
);
CREATE INDEX IF NOT EXISTS ix_fin_balances_day ON fin_balances (day);
CREATE INDEX IF NOT EXISTS ix_fin_balances_kv ON fin_balances (kv_ref);

CREATE TABLE IF NOT EXISTS fin_transactions (
    id               BIGSERIAL PRIMARY KEY,
    account_id       BIGINT       NOT NULL REFERENCES fin_accounts(id),
    external_hash    VARCHAR(200) NOT NULL UNIQUE,
    op_type          VARCHAR(24)  NOT NULL,          -- statement | card | execution | transaction_log | deposit | withdrawal | transfer | convert
    at               TIMESTAMPTZ  NOT NULL,
    day              DATE         NOT NULL,          -- день по ICT, как в KV
    amount           NUMERIC(38, 8) NOT NULL,        -- со знаком: расход < 0
    currency         VARCHAR(16),
    balance_after    NUMERIC(38, 8),
    counterparty_raw TEXT,
    category         TEXT,
    description      TEXT,
    raw              JSONB        NOT NULL DEFAULT '{}'::jsonb,
    status           VARCHAR(16),                    -- explained | unknown | needs_owner (F5); NULL — не разбиралась
    explanation      TEXT,
    explained_by     VARCHAR(16),                    -- rule | agent | vera | owner
    confidence       REAL,
    explained_at     TIMESTAMP,
    kv_ref           VARCHAR(200),                   -- <kind>/<id> документа KV; NULL — только в таблицах
    updated_at       TIMESTAMP    NOT NULL DEFAULT (now() AT TIME ZONE 'UTC')
);
CREATE INDEX IF NOT EXISTS ix_fin_tx_account_at ON fin_transactions (account_id, at DESC);
CREATE INDEX IF NOT EXISTS ix_fin_tx_at ON fin_transactions (at DESC, id DESC);
CREATE INDEX IF NOT EXISTS ix_fin_tx_status ON fin_transactions (status, at DESC);
CREATE INDEX IF NOT EXISTS ix_fin_tx_kv ON fin_transactions (kv_ref);

-- Проводки — деньги счёта с внешним миром: выписка Mono, карта Bybit,
-- пополнение и вывод. Сделки, журнал изменений баланса, внутренние переводы
-- и конвертации — журналы биржи: они повторяют те же деньги внутри Bybit,
-- поэтому суммы и графики берут только fin_postings.
CREATE OR REPLACE VIEW fin_postings AS
    SELECT * FROM fin_transactions WHERE op_type IN ('statement', 'card', 'deposit', 'withdrawal');

CREATE TABLE IF NOT EXISTS fin_tx_links (
    tx_id       BIGINT      NOT NULL REFERENCES fin_transactions(id) ON DELETE CASCADE,
    event_id    BIGINT      NOT NULL,
    kind        VARCHAR(24) NOT NULL,                -- receipt | agreement | message …
    confidence  REAL,
    decided_by  VARCHAR(64),
    created_at  TIMESTAMP   NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),
    PRIMARY KEY (tx_id, event_id)
);

-- Ручные записи (kind=finance), поля ledger.Record; полный документ — в kv.
CREATE TABLE IF NOT EXISTS fin_records (
    id              VARCHAR(128) PRIMARY KEY,         -- тот же id, что в KV
    rev             INTEGER,
    kind            VARCHAR(16),
    day             DATE,
    amount          NUMERIC(38, 8),
    currency        VARCHAR(8),
    title           TEXT,
    category        TEXT,
    account         TEXT,
    target          TEXT,
    target_amount   NUMERIC(38, 8),
    target_currency VARCHAR(8),
    settled         DATE,
    archived        BOOLEAN,
    payer           VARCHAR(16),
    account_owner   VARCHAR(16),
    repeat          VARCHAR(16),
    payments        JSONB,
    source          TEXT,
    kv              JSONB        NOT NULL,
    updated_at      TIMESTAMP    NOT NULL DEFAULT (now() AT TIME ZONE 'UTC')
);
CREATE INDEX IF NOT EXISTS ix_fin_records_day ON fin_records (day);

-- Состояние синхронизации по источнику и ручке: курсор, последний ответ
-- провайдера (код и текст, без ключей и подписей), недостающее право.
CREATE TABLE IF NOT EXISTS fin_sync_state (
    source             VARCHAR(16)  NOT NULL,          -- mono | bybit
    scope              VARCHAR(80)  NOT NULL,          -- владелец Mono или хеш ключа Bybit
    endpoint           VARCHAR(80)  NOT NULL,          -- путь ручки или 'profile'
    cursor_ms          BIGINT,                         -- импортировано по этот момент
    last_attempt_at    TIMESTAMP,
    last_ok_at         TIMESTAMP,
    ret_code           BIGINT,
    ret_msg            VARCHAR(300),
    missing_permission VARCHAR(120),
    imported           BIGINT       NOT NULL DEFAULT 0,
    kv                 JSONB,                          -- копия документа состояния KV без шифра
    updated_at         TIMESTAMP    NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),
    PRIMARY KEY (source, scope, endpoint)
);

COMMIT;
