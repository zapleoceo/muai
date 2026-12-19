-- H1 «Вера — единый MCP-хаб» (T1 §18.2, docs/mcp-hub.md). Только добавляющая, идемпотентная.
-- 1) hub_categories: категории коннекторов в базе, а не в коде — новая добавляется из пульта.
-- 2) hub_upstreams: категория, строка «что умеет», темы прямого источника, срок кеша ответов,
--    время последнего успеха и задержка проверки — для /hub/status и каталога.
-- 3) hub_agents.tools_mode: full (все инструменты) | catalog (три инструмента каталога, H2).
-- 4) NOTIFY console_live 'hub': экран «Хаб» и виджет «коннекторы N из M» обновляются сразу
--    после проверки здоровья, если состояние коннектора изменилось.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS hub_categories (
    id         VARCHAR(16)  PRIMARY KEY,
    title      VARCHAR(64)  NOT NULL,
    sort       INTEGER      NOT NULL DEFAULT 100,
    created_at TIMESTAMP    NOT NULL DEFAULT NOW()
);

INSERT INTO hub_categories (id, title, sort) VALUES
 ('memory',   'Память',    10),
 ('comms',    'Переписка', 20),
 ('money',    'Деньги',    30),
 ('agents',   'Агенты',    40),
 ('projects', 'Проекты',   50),
 ('personal', 'Личное',    60)
ON CONFLICT (id) DO NOTHING;

ALTER TABLE hub_upstreams ADD COLUMN IF NOT EXISTS category_id VARCHAR(16)
    REFERENCES hub_categories (id) ON UPDATE CASCADE ON DELETE SET NULL;
ALTER TABLE hub_upstreams ADD COLUMN IF NOT EXISTS summary     VARCHAR(200) NOT NULL DEFAULT '';
ALTER TABLE hub_upstreams ADD COLUMN IF NOT EXISTS direct_for  JSONB        NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE hub_upstreams ADD COLUMN IF NOT EXISTS cache_ttl_s INTEGER      NOT NULL DEFAULT 60;
ALTER TABLE hub_upstreams ADD COLUMN IF NOT EXISTS last_ok_at  TIMESTAMP;
ALTER TABLE hub_upstreams ADD COLUMN IF NOT EXISTS latency_ms  INTEGER;

ALTER TABLE hub_agents ADD COLUMN IF NOT EXISTS tools_mode VARCHAR(8) NOT NULL DEFAULT 'full';

-- Стартовая раскладка (T1 §18.2 п.1). Только пустые поля: правки из пульта не затираются.
UPDATE hub_upstreams u SET category_id = m.cat,
       summary = CASE WHEN u.summary = '' THEN m.summary ELSE u.summary END
FROM (VALUES
 ('vera',     'memory',    'memory',   'Личная память: письма, Telegram, Slack, факты, поиск и запись'),
 ('vera',     'room',      'agents',   'Комната агентов и Офис: карточки, сообщения, аренды'),
 ('aib',      'video',     'agents',   'Брокер: генерация видео'),
 ('sniffer',  'catalog',   'projects', 'Сниффер: публичный каталог объявлений'),
 ('sniffer',  'personal',  'projects', 'Сниффер: личные рассылки владельца'),
 ('itstep',   'crm',       'projects', 'IT STEP CRM'),
 ('itstep',   'sintos',    'projects', 'SintOS (IT STEP)'),
 ('itstep',   'atlassian', 'projects', 'Jira и Confluence'),
 ('personal', 'google',    'personal', 'Почта, календарь и диск Google'),
 ('personal', 'telegram',  'comms',    'Личный Telegram: чаты, история, поиск, отправка'),
 ('stepan',   'stepan',    'projects', 'Stepan2')
) AS m(project, slug, cat, summary)
WHERE u.project = m.project AND u.slug = m.slug AND u.category_id IS NULL;

CREATE OR REPLACE FUNCTION console_live_notify() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('console_live', TG_ARGV[0]);
    RETURN NULL;
END $$;

-- Проверка здоровья пишет каждую минуту; будим пульт только при видимой перемене.
CREATE OR REPLACE TRIGGER console_live_hub_upstreams AFTER UPDATE ON hub_upstreams
FOR EACH ROW WHEN (
    OLD.health IS DISTINCT FROM NEW.health
    OR OLD.enabled IS DISTINCT FROM NEW.enabled
    OR OLD.tool_count IS DISTINCT FROM NEW.tool_count
    OR OLD.category_id IS DISTINCT FROM NEW.category_id
    OR OLD.title IS DISTINCT FROM NEW.title
    OR OLD.summary IS DISTINCT FROM NEW.summary
    OR (OLD.secret_enc IS NULL) <> (NEW.secret_enc IS NULL)
) EXECUTE FUNCTION console_live_notify('hub');

CREATE OR REPLACE TRIGGER console_live_hub_upstreams_set AFTER INSERT OR DELETE ON hub_upstreams
FOR EACH STATEMENT EXECUTE FUNCTION console_live_notify('hub');

CREATE OR REPLACE TRIGGER console_live_hub_categories AFTER INSERT OR UPDATE OR DELETE ON hub_categories
FOR EACH STATEMENT EXECUTE FUNCTION console_live_notify('hub');

INSERT INTO schema_migrations (version, note)
VALUES ('102_hub_categories', 'H1: категории хаба, поля коннекторов, tools_mode агентов, тема hub')
ON CONFLICT (version) DO NOTHING;

COMMIT;

-- Rollback: DROP TRIGGER console_live_hub_* ; ALTER TABLE hub_upstreams DROP COLUMN category_id,
-- summary, direct_for, cache_ttl_s, last_ok_at, latency_ms; ALTER TABLE hub_agents DROP COLUMN
-- tools_mode; DROP TABLE hub_categories.
