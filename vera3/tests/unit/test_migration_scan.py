"""Сканер миграций: что требует метки автора, а что нет."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

VERA3 = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(VERA3 / "scripts"))

from migration_scan import BREAKING, REMOVAL, concurrent, scan, unmarked  # noqa: E402

REMOVES = [
    "drop table users;", "DROP FOREIGN TABLE f;", "ALTER TABLE a\n DROP COLUMN b;", "ALTER TABLE a DROP b;",
    "ALTER TABLE a DROP IF EXISTS b;", 'ALTER TABLE "a" DROP "b";', "TRUNCATE a;", "DELETE FROM a WHERE id = 1;",
    "delete/**/from a;", "/* -- */ DROP TABLE a;", "/* a /* b */ -- */ DROP TABLE a;", "SELECT 'x -- y'; DROP TABLE a;",
    "UPDATE a SET b = 1 WHERE true;", "UPDATE a SET b = 1 WHERE (TRUE) RETURNING id;", "UPDATE a SET b = 1 WHERE 1 = 1;",
    "UPDATE a SET b = 1 WHERE id = 5 OR true;", "UPDATE a SET b = 1;", "UPDATE a SET b = (SELECT c FROM d WHERE d.id = 1);",
    "WITH x AS (UPDATE a SET b = 1 RETURNING id) SELECT * FROM x WHERE id = 1;",
    "DROP EXTENSION vector;", "DROP TYPE t CASCADE;", "DROP DOMAIN d;", "DROP VIEW v CASCADE;", "DROP SEQUENCE s;",
    "DROP FUNCTION f() CASCADE;", "MERGE INTO a USING b ON a.id = b.id WHEN MATCHED THEN DELETE;",
    "ALTER TABLE a DETACH PARTITION a1;", "DO $$ BEGIN EXECUTE 'DROP TABLE a'; END $$;",
    "DO $$ DECLARE q text := 'DROP TABLE a'; BEGIN EXECUTE q; END $$;", "DO 'BEGIN DELETE FROM a; END';",
    "DO $$ BEGIN EXECUTE format('DROP ' || 'TABLE %I', 'a'); END $$;", "SELECT 'DROP TABLE a' \\gexec\n",
    "CREATE FUNCTION f() RETURNS trigger AS $f$ BEGIN DELETE FROM a WHERE id = 1; RETURN NULL; END $f$ LANGUAGE plpgsql;",
    "\\i other.sql\n", "SELECT E'it\\'s'; DROP TABLE a;",
    "CREATE TEMP TABLE t (id int); DROP TABLE t, a;", "DROP TABLE t; CREATE TEMP TABLE t (id int);",
    "CREATE TEMP TABLE t (id int); DROP TABLE t; DROP TABLE t;",
]
BREAKS = [
    "ALTER TABLE a RENAME TO b;", "ALTER TABLE a RENAME COLUMN b TO c;", "ALTER TABLE a RENAME b TO c;",
    "ALTER TYPE t RENAME VALUE 'a' TO 'b';", "ALTER TABLE a ALTER COLUMN b TYPE int USING b::int;",
    "ALTER TABLE a ALTER b SET DATA TYPE text;", "ALTER TABLE a ALTER COLUMN b SET NOT NULL;", "DROP VIEW v;",
    "ALTER TABLE a ADD COLUMN b int NOT NULL;", "ALTER TABLE a ADD b int, ADD COLUMN IF NOT EXISTS c numeric(8, 2) NOT NULL;",
    "ALTER TABLE a ADD CONSTRAINT c CHECK (b > 0) NOT VALID;", "ALTER TABLE a DROP CONSTRAINT c, ADD CHECK (b > 0);",
    "ALTER TABLE a ADD CONSTRAINT c UNIQUE (b);", "CREATE UNIQUE INDEX i ON a (b);", "CREATE UNIQUE INDEX ON public.a (b);",
    "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS i ON a (b) WHERE b IS NOT NULL;",
    "CREATE TABLE t (id int); CREATE UNIQUE INDEX i ON a (b);", "DO $$ BEGIN ALTER TABLE a ADD CONSTRAINT c CHECK (b > 0); END $$;",
    "ALTER TABLE a SET SCHEMA old;", "ALTER FUNCTION f() SET SCHEMA old;", "DROP FUNCTION IF EXISTS f(int);", "DROP PROCEDURE p;",
]
FINE = [
    "-- DROP TABLE users;\nSELECT 1;", "/* DROP TABLE a; */ SELECT 1;", "SELECT 1; -- it's DELETE FROM a\n",
    "SELECT 'DELETE FROM a';", "COMMENT ON TABLE a IS 'do not DROP TABLE a';", "REVOKE TRUNCATE ON a FROM r;",
    "GRANT SELECT, TRUNCATE ON a TO r;", "CREATE TRIGGER t BEFORE TRUNCATE ON a EXECUTE FUNCTION f();",
    "CREATE TRIGGER t AFTER INSERT OR UPDATE OF b ON a FOR EACH ROW EXECUTE FUNCTION f();",
    "CREATE TEMP TABLE t (id int); DELETE FROM t; TRUNCATE t; UPDATE t SET id = 1; DROP TABLE t;",
    "DROP INDEX i;", "DROP TRIGGER t ON a;", "ALTER TABLE a DROP CONSTRAINT c;",
    "ALTER TABLE a DROP CONSTRAINT c, ADD CONSTRAINT c FOREIGN KEY (b) REFERENCES d ON DELETE CASCADE;",
    "ALTER TABLE a ALTER COLUMN b DROP NOT NULL, ALTER b DROP DEFAULT;", "ALTER TABLE a ADD COLUMN dropped int;",
    "CREATE TABLE a (b int REFERENCES c ON DELETE CASCADE);", "UPDATE a SET b = 1 WHERE b IS NULL;",
    "INSERT INTO a VALUES (1) ON CONFLICT (id) DO UPDATE SET b = 1;", "SELECT * FROM a FOR UPDATE;",
    "ALTER TABLE a RENAME CONSTRAINT x TO y;", "ALTER INDEX i RENAME TO j;",
    "ALTER TABLE a ADD COLUMN b int NOT NULL DEFAULT 0, ADD c text CHECK (c IS NOT NULL OR b > 0);",
    "ALTER TABLE a ADD COLUMN id bigserial PRIMARY KEY;", "ALTER TABLE a ADD b int NOT NULL GENERATED ALWAYS AS (c + 1) STORED;",
    "CREATE TABLE IF NOT EXISTS t (id int NOT NULL CHECK (id > 0)); CREATE UNIQUE INDEX i ON public.t (id);",
    "CREATE TABLE t (id int); ALTER TABLE t ADD CONSTRAINT c CHECK (id > 0); ALTER TABLE t ADD b int NOT NULL;",
    "CREATE TABLE t (id int); DO $$ BEGIN ALTER TABLE t ADD CONSTRAINT c CHECK (id > 0); END $$;",
    "CREATE TEMP TABLE t (id int); CREATE UNIQUE INDEX i ON t (id);", "CREATE INDEX i ON a (b);",
    "CREATE OR REPLACE FUNCTION f() RETURNS int AS $$ SELECT 1 $$ LANGUAGE sql;", "UPDATE a SET b = c.d FROM c WHERE a.id = c.id;",
    "DROP VIEW IF EXISTS v; CREATE VIEW v AS SELECT 1;", "\\set ON_ERROR_STOP on\nSELECT 1;",
]


@pytest.mark.parametrize("sql", REMOVES)
def test_removal_needs_a_mark(sql):
    assert REMOVAL in {item.mark for item in scan(sql)}


@pytest.mark.parametrize("sql", BREAKS)
def test_change_unsafe_for_the_previous_code_needs_its_own_mark(sql):
    assert {item.mark for item in scan(sql)} == {BREAKING}
    assert unmarked(f"-- {REMOVAL}: причина\n{sql}")
    assert unmarked(f"-- {BREAKING}: причина\n{sql}") == []


@pytest.mark.parametrize("sql", FINE)
def test_additive_sql_is_not_stopped(sql):
    assert scan(sql) == []


def test_mark_needs_a_reason_and_covers_only_its_kind():
    both = "DROP TABLE a; ALTER TABLE b RENAME TO c;"
    assert len(unmarked(f"-- {REMOVAL}:\n{both}")) == 2
    assert [item.mark for item in unmarked(f"-- {REMOVAL}: пуста\n{both}")] == [BREAKING]


def test_concurrent_indexes_and_long_locks():
    build = "SET lock_timeout = '5s';\nCREATE INDEX CONCURRENTLY IF NOT EXISTS ix_a ON a (b);"
    assert concurrent(build) == ["only", "ix_a"]
    assert concurrent(f"{build} ALTER TABLE a ADD c int;") == ["mixed", "ix_a"]
    assert concurrent("-- CREATE INDEX CONCURRENTLY ix_a ON a (b);\nSELECT 1;") == ["mixed"]


def test_known_files_of_the_repository():
    """Уже накатанные файлы: сканер должен находить в них то, что они правда делают."""
    marks = {path.stem: {item.mark for item in scan(path.read_text(encoding="utf-8"))}
             for path in (VERA3 / "infra" / "migrations").glob("*.sql")}
    for name in ("008_drop_tokens_table", "009_drop_backfill_jobs", "017_relationships_dedupe_unique",
                 "023_drop_sources_table", "039_drop_event_embeddings_jsonb"):
        assert REMOVAL in marks[name], name
    for name in ("062_office_file_expiry", "110_fin_tx_links_one_receipt", "118_room_qa"):
        assert marks[name] == {BREAKING}, name
    for name in ("129_knowledge_queue", "131_executor_names", "132_broker_scale_log", "133_fin_explain_rule_kind", "134_room_tasks_indexes", "135_knowledge_facts_index", "108_financier_runs"):
        assert marks[name] == set(), name
