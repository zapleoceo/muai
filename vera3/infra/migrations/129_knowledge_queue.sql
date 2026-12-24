-- 129: очередь фактов слоя знаний (docs/knowledge-wiki.md, этап 2). Только добавляет таблицы и триггеры.
--   knowledge_events  — последняя учтённая мутация каждого события и обработанный seq (остаётся и после отзыва).
--   knowledge_queue   — одна строка на мутацию: вид, приоритет, отсев, статус, попытки.
--   knowledge_cursors — где идёт проход архива и какие закрытые источники он пропустил.
--   knowledge_changes — номера событий, которые появились, изменились или исчезли; очередь их забирает и удаляет.
--   knowledge_facts   — версии фактов. На этапе 2 в работе не пишутся.
-- Текста сообщений в таблицах нет, только ссылки и хэши. Роли vera_ro таблицы не выданы: её список явный (037).
--
-- Триггеры на events пишут в knowledge_changes один номер строки и только по событиям, разбор которых закончен.
-- Они работают с момента наката, поэтому накатывать перед включением KNOWLEDGE_QUEUE=shadow, а не заранее:
-- при off журнал никто не разбирает. Накат — только вместе с коротким пробным shadow, порядок и пределы — docs/knowledge-wiki.md.
--
-- Накат: scripts/apply_migration.sh infra/migrations/129_knowledge_queue.sql (после 120: проход идёт по её индексу).
-- Откат: KNOWLEDGE_QUEUE=off, пересоздать brain-triage, затем
-- infra/migrations/rollback/129_knowledge_queue.down.sql. Данные событий не затрагиваются.
-- Накат ПОСЛЕ слияния и выкладки, в согласованном окне пробного shadow; до этого монитор о ней молчит.
-- deferred-until: 2027-01-31

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS knowledge_events (
    event_key     VARCHAR(32)  PRIMARY KEY,           -- хэш (source, account, event_id)
    source        VARCHAR(50)  NOT NULL,
    account       VARCHAR(255),
    event_id      VARCHAR(255) NOT NULL,              -- events.source_event_id
    event_row_id  BIGINT,                             -- events.id; NULL — строки больше нет или у неё другой ключ
    revision      VARCHAR(64)  NOT NULL,
    seq           INTEGER      NOT NULL CHECK (seq > 0),
    retracted     BOOLEAN      NOT NULL DEFAULT false,
    processed_seq INTEGER      NOT NULL DEFAULT 0,
    updated_at    TIMESTAMP    NOT NULL DEFAULT (now() AT TIME ZONE 'UTC')
);
CREATE INDEX IF NOT EXISTS ix_knowledge_events_row ON knowledge_events (event_row_id);

CREATE TABLE IF NOT EXISTS knowledge_queue (
    queue_key  VARCHAR(64) PRIMARY KEY,
    event_key  VARCHAR(32) NOT NULL REFERENCES knowledge_events (event_key),
    seq        INTEGER     NOT NULL,
    revision   VARCHAR(64) NOT NULL,
    change     VARCHAR(12) NOT NULL CHECK (change IN ('new', 'changed', 'retracted')),
    route      VARCHAR(12) NOT NULL CHECK (route IN ('drop', 'rules', 'model', 'review')),
    reason     VARCHAR(40) NOT NULL,                  -- причина отсева
    priority   SMALLINT    NOT NULL,                  -- меньше — раньше
    status     VARCHAR(12) NOT NULL CHECK (status IN ('pending', 'processing', 'done', 'skipped', 'failed')),
    outcome    VARCHAR(40),                           -- чем кончилась обработка
    attempts   SMALLINT    NOT NULL DEFAULT 0,
    retry_at   TIMESTAMP,
    started_at TIMESTAMP,
    lease      VARCHAR(32),                           -- метка выдачи: закрыть строку может только её держатель
    created_at TIMESTAMP   NOT NULL,
    updated_at TIMESTAMP   NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_knowledge_queue_event_seq ON knowledge_queue (event_key, seq);
CREATE INDEX IF NOT EXISTS ix_knowledge_queue_pending ON knowledge_queue (priority, created_at)
    WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS ix_knowledge_queue_processing ON knowledge_queue (started_at)
    WHERE status = 'processing';

CREATE TABLE IF NOT EXISTS knowledge_cursors (
    name        VARCHAR(20) PRIMARY KEY,
    received_at TIMESTAMP,
    event_id    BIGINT      NOT NULL DEFAULT 0,       -- events.id
    closed      JSONB       NOT NULL DEFAULT '[]',    -- пропущенное: [источник, аккаунт, число событий]
    losses      BIGINT      NOT NULL DEFAULT 0,       -- сколько потерь журнала уже замечено
    loss_xid    BIGINT,                               -- перечитать архив, когда закончатся транзакции до этой
    journal_floor BIGINT    NOT NULL DEFAULT 0,       -- до какого номера журнал разобран
    updated_at  TIMESTAMP   NOT NULL
);

CREATE TABLE IF NOT EXISTS knowledge_changes (
    id           BIGSERIAL PRIMARY KEY,
    event_row_id BIGINT    NOT NULL,
    created_at   TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'UTC')
);

CREATE TABLE IF NOT EXISTS knowledge_facts (
    fact_id      VARCHAR(20)  NOT NULL,
    version      INTEGER      NOT NULL CHECK (version > 0),
    current      BOOLEAN      NOT NULL,               -- последняя версия факта
    event_key    VARCHAR(32)  NOT NULL REFERENCES knowledge_events (event_key),
    revision     VARCHAR(64)  NOT NULL,
    seq          INTEGER      NOT NULL,
    entity_id    VARCHAR(64)  NOT NULL,
    attribute    VARCHAR(120) NOT NULL,
    value        TEXT         NOT NULL,
    unit         VARCHAR(40),
    author       VARCHAR(255) NOT NULL,
    valid_from   TIMESTAMP,
    valid_to     TIMESTAMP,
    status       VARCHAR(12)  NOT NULL
                 CHECK (status IN ('proposed', 'confirmed', 'disputed', 'superseded', 'retracted')),
    derived_from JSONB        NOT NULL DEFAULT '[]',
    created_at   TIMESTAMP    NOT NULL DEFAULT (now() AT TIME ZONE 'UTC'),
    PRIMARY KEY (fact_id, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_knowledge_facts_current ON knowledge_facts (fact_id) WHERE current;
CREATE INDEX IF NOT EXISTS ix_knowledge_facts_event ON knowledge_facts (event_key) WHERE current;
CREATE INDEX IF NOT EXISTS ix_knowledge_facts_basis ON knowledge_facts USING gin (derived_from jsonb_path_ops)
    WHERE current;

-- Сколько записей журнала потеряно. Последовательность растёт, даже когда в таблицу писать нельзя, и не откатывается.
CREATE SEQUENCE IF NOT EXISTS knowledge_change_losses;

-- Сбой журнала не срывает запись события: событие важнее, а потерю видно по счётчику, и проход её восстановит.
-- Предел: когда неразобранных номеров 100 000 (около 10 МБ), журнал не растёт, событие только считается потерей.
-- Так он ограничен, даже если тень выключили, а откат забыли.
-- SECURITY DEFINER: пишущей в events роли не нужны права на журнал. Поэтому имена полные, в search_path нет public,
-- а право вызова у PUBLIC отозвано. lock_timeout: чужой замок не держит приём.
CREATE OR REPLACE FUNCTION public.knowledge_change_enqueue() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path = pg_catalog, pg_temp SET lock_timeout = '1s' AS $$
DECLARE
    waiting BIGINT;
BEGIN
    SELECT q.last_value - COALESCE(
        (SELECT c.journal_floor FROM public.knowledge_cursors c WHERE c.name = 'archive'), 0)
    INTO waiting FROM public.knowledge_changes_id_seq q;
    IF waiting >= 100000 THEN
        PERFORM pg_catalog.nextval('public.knowledge_change_losses');
        RETURN NULL;
    END IF;
    INSERT INTO public.knowledge_changes (event_row_id)
    VALUES (CASE WHEN TG_OP = 'DELETE' THEN OLD.id ELSE NEW.id END);
    RETURN NULL;
EXCEPTION WHEN OTHERS THEN
    RAISE WARNING 'knowledge_changes: запись журнала потеряна, SQLSTATE %', SQLSTATE;
    BEGIN
        PERFORM pg_catalog.nextval('public.knowledge_change_losses');
    EXCEPTION WHEN OTHERS THEN
        RAISE WARNING 'knowledge_change_losses: потеря не посчитана, SQLSTATE %', SQLSTATE;
    END;
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION public.knowledge_change_enqueue() FROM PUBLIC;

-- Пока разбор события не закончен, важность и проект неизвестны: запись придёт со сменой статуса.
CREATE OR REPLACE TRIGGER knowledge_event_added AFTER INSERT ON public.events
FOR EACH ROW WHEN (NEW.triage_status NOT IN ('pending', 'processing', 'media_pending', 'error'))
EXECUTE FUNCTION public.knowledge_change_enqueue();

CREATE OR REPLACE TRIGGER knowledge_event_changed
AFTER UPDATE OF triage_status, content_text, transcript_text, source, account, source_event_id, metadata
ON public.events
FOR EACH ROW WHEN (
    NEW.triage_status NOT IN ('pending', 'processing', 'media_pending', 'error')
    AND (OLD.triage_status, OLD.source, OLD.account, OLD.source_event_id, OLD.content_text, OLD.transcript_text,
         OLD.metadata->>'board_id')
        IS DISTINCT FROM
        (NEW.triage_status, NEW.source, NEW.account, NEW.source_event_id, NEW.content_text, NEW.transcript_text,
         NEW.metadata->>'board_id'))
EXECUTE FUNCTION public.knowledge_change_enqueue();

CREATE OR REPLACE TRIGGER knowledge_event_removed AFTER DELETE ON public.events
FOR EACH ROW EXECUTE FUNCTION public.knowledge_change_enqueue();

-- Функция работает с правами владельца, поэтому подложить ей таблицу заранее не должен иметь возможности никто.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_namespace n JOIN pg_roles r ON r.oid = n.nspowner WHERE n.nspname = 'public'
               AND NOT (r.rolsuper OR r.rolname IN (current_user, 'pg_database_owner'))) THEN
        RAISE EXCEPTION '129: схемой public владеет посторонняя роль';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_namespace n, aclexplode(COALESCE(n.nspacl, acldefault('n', n.nspowner))) a
               WHERE n.nspname = 'public' AND a.grantee = 0 AND a.privilege_type = 'CREATE') THEN
        RAISE EXCEPTION '129: PUBLIC может создавать объекты в схеме public'
            USING HINT = 'REVOKE CREATE ON SCHEMA public FROM PUBLIC';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner
               WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'S')
               AND c.relname LIKE 'knowledge\_%' AND r.rolname <> current_user) THEN
        RAISE EXCEPTION '129: таблицей knowledge_* владеет другая роль';
    END IF;
END $$;

COMMIT;
