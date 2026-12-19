-- 090: собственные таблицы Входящих (Офис с нуля, T1 §4.1, часть I1).
--
-- Сейчас Входящие живут в общей JSON-таблице console_studio_items (kind
-- inbox_job — задание разбора, inbox_receipt — решение). Здесь — их
-- собственное хранилище с колонками, которое читают Сервер-диспетчер (D1),
-- экран (I2), лента дашборда (K4), FinanceSource (F4) и «Агенты» (A3) через
-- vera_shared.inbox.repo. Наполняет его зеркало из 091.
--
-- Текст сообщений сюда не копируется: только summary (до 300 символов) и
-- ссылки (source_kind + source_ref). Времена — UTC без пояса, как у events.
--
-- Переходные колонки kv_receipt / kv_job — точная копия документов KV без
-- поля due (срок аренды). Нужны, пока экран читает старый формат решения
-- (INBOX_STORE=tables даёт тот же ответ, что kv). Снимаются вместе со старым
-- путём записи отдельной карточкой (T1 §10: двойная запись → сверка → чтение
-- → неделя → снятие).
--
-- Только добавляет; данные не меняются. Идемпотентна.
-- Накат: scripts/apply_migration.sh infra/migrations/090_inbox_items.sql

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS inbox_items (
    id            BIGSERIAL PRIMARY KEY,
    source_kind   VARCHAR(16)  NOT NULL,          -- event | transaction | system
    source_ref    VARCHAR(128) NOT NULL,          -- events.id | fin_transactions.id | ключ
    source        VARCHAR(50),                    -- telegram, gmail, bybit, mono …
    account       VARCHAR(255),
    received_at   TIMESTAMP,
    occurred_at   TIMESTAMP,
    kind          VARCHAR(16),                    -- message | notification | security | receipt | transaction | media
    status        VARCHAR(16)  NOT NULL DEFAULT 'new',  -- new | deciding | decided | closed
    reaction      VARCHAR(24),                    -- assign | reply_needed | no_action | spam | expected | security_alert | to_finance | needs_owner
    decision      VARCHAR(32),                    -- решение старого формата: action | pending | memory | noise | work …
    summary       VARCHAR(300),
    reason        TEXT,
    thread_key    VARCHAR(255),
    counterparty_entity_id BIGINT,
    task_id       VARCHAR(128),
    owner_action_id BIGINT,
    tx_id         BIGINT,
    decided_at    TIMESTAMP,
    decided_by    VARCHAR(128),                   -- rule:<имя> | queue:<имя>@<версия>/<шаг> | kv:<вид>
    decision_ms   INTEGER,
    sla_state     VARCHAR(16),                    -- in_time | late | breach_model | breach_queue
    job_state     VARCHAR(16),                    -- queued | deciding | specialist | fallback | decided | existing | excluded
    steps         JSONB        NOT NULL DEFAULT '[]'::jsonb,  -- [{step, state, at, ms}] для живой ленты (K4)
    kv_receipt    JSONB,
    kv_job        JSONB,
    updated_at    TIMESTAMP    NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),
    CONSTRAINT uq_inbox_items_source UNIQUE (source_kind, source_ref)
);

CREATE INDEX IF NOT EXISTS ix_inbox_items_received ON inbox_items (received_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS ix_inbox_items_status ON inbox_items (status, received_at DESC);
CREATE INDEX IF NOT EXISTS ix_inbox_items_task ON inbox_items (task_id) WHERE task_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_inbox_items_updated ON inbox_items (updated_at, id);

CREATE TABLE IF NOT EXISTS inbox_attempts (
    item_id     BIGINT      NOT NULL REFERENCES inbox_items(id) ON DELETE CASCADE,
    n           SMALLINT    NOT NULL,
    queue       VARCHAR(128),
    step        SMALLINT,
    provider    VARCHAR(64),
    model       VARCHAR(128),
    ms          INTEGER,
    outcome     VARCHAR(24) NOT NULL,             -- ok | timeout | error | rejected
    error_kind  VARCHAR(64),
    at          TIMESTAMP   NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),
    PRIMARY KEY (item_id, n)
);

COMMIT;
