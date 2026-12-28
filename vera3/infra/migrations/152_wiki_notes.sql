-- 152: разделы тем Wiki и подтверждённые человеком записи в них (docs/knowledge-wiki.md, «Разделы и записи»).
--   wiki_sections       — именованный раздел темы; personal — отметка «личное», ставится при создании и не меняется.
--   wiki_notes          — запись раздела: вид (факт / заметка / гипотеза), действующая версия, ключ защиты от дублей.
--   wiki_note_versions  — каждая версия записи: текст, источник, кто подтвердил, причина правки. Версии не правятся.
--   wiki_journal        — журнал действий без текста записей: кто, что, над чем, какая версия.
-- Таблицы лежат в той же базе, что и остальное Wiki; своей отдельной базы нет. Роли vera_ro они не выданы: её список явный (037).
-- Сама ничего не включает: инструменты `vera/wiki` работают только после включения коннектора в хабе.
-- breaks-previous-ok: только новые таблицы, прежний код их не читает
--
-- Накат: scripts/apply_migration.sh infra/migrations/152_wiki_notes.sql ДО выкладки кода.
-- Откат: сначала вернуть код, затем infra/migrations/rollback/152_wiki_notes.down.sql (записи пропадут: нужна копия).

\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS wiki_sections (
    id          BIGSERIAL    PRIMARY KEY,
    topic_key   VARCHAR(64)  NOT NULL,                  -- entity:<id> или project:<ключ>, как у фактов
    title       VARCHAR(120) NOT NULL,
    title_norm  VARCHAR(120) NOT NULL,                  -- название без регистра и лишних пробелов: по нему ищут дубль
    personal    BOOLEAN      NOT NULL,                  -- явная отметка «личное», задаётся до первой записи
    entity_id   INTEGER,                                -- карточка человека, к которой привязан личный раздел
    created_by  VARCHAR(40)  NOT NULL,
    created_at  TIMESTAMP    NOT NULL,
    CONSTRAINT wiki_sections_personal_person CHECK (NOT personal OR entity_id IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_wiki_sections_title ON wiki_sections (topic_key, title_norm);

CREATE TABLE IF NOT EXISTS wiki_notes (
    note_id     VARCHAR(24)  PRIMARY KEY,
    section_id  BIGINT       NOT NULL REFERENCES wiki_sections (id),
    kind        VARCHAR(12)  NOT NULL CHECK (kind IN ('fact', 'note', 'hypothesis')),
    version     INTEGER      NOT NULL CHECK (version >= 1),
    status      VARCHAR(10)  NOT NULL CHECK (status IN ('active', 'retracted')),
    dedupe      VARCHAR(64)  NOT NULL,                  -- хэш вида и текста: тот же текст в разделе второй раз не пишется
    created_at  TIMESTAMP    NOT NULL,
    updated_at  TIMESTAMP    NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_wiki_notes_live ON wiki_notes (section_id, dedupe) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS ix_wiki_notes_section ON wiki_notes (section_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS wiki_note_versions (
    note_id         VARCHAR(24)  NOT NULL REFERENCES wiki_notes (note_id),
    version         INTEGER      NOT NULL CHECK (version >= 1),
    kind            VARCHAR(12)  NOT NULL CHECK (kind IN ('fact', 'note', 'hypothesis')),
    status          VARCHAR(10)  NOT NULL CHECK (status IN ('active', 'retracted')),
    body            TEXT         NOT NULL,
    source_kind     VARCHAR(20)  NOT NULL CHECK (source_kind IN ('event', 'owner_statement')),
    source_event_id BIGINT,                             -- events.id; у слова владельца пусто
    source_event_fingerprint VARCHAR(64),              -- точный источник и ревизия; NULL закрывает старую ссылку
    source_label    VARCHAR(160),                       -- когда и где сказано, без пересказа содержания
    confirmed       BOOLEAN      NOT NULL CHECK (confirmed),
    actor           VARCHAR(40)  NOT NULL,
    reason          VARCHAR(200),
    at              TIMESTAMP    NOT NULL,
    PRIMARY KEY (note_id, version),
    CONSTRAINT wiki_versions_source CHECK (
        (source_kind = 'event' AND source_event_id IS NOT NULL)
        OR (source_kind = 'owner_statement' AND source_label IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS wiki_journal (
    id          BIGSERIAL    PRIMARY KEY,
    at          TIMESTAMP    NOT NULL,
    actor       VARCHAR(40)  NOT NULL,
    action      VARCHAR(20)  NOT NULL CHECK (action IN ('section_create', 'note_add', 'note_edit', 'note_retract')),
    section_id  BIGINT       NOT NULL,
    note_id     VARCHAR(24),
    version     INTEGER
);

REVOKE ALL ON wiki_sections, wiki_notes, wiki_note_versions, wiki_journal FROM PUBLIC;

COMMIT;
