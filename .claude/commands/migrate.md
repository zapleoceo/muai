# /migrate

Add a SQL migration to Vera 3. The deploy applies it: the author does not run anything on the server.

## Facts

- Files live in `vera3/infra/migrations/NNN_name.sql`. The file name is the version in the
  `schema_migrations` table, so never rename an applied file and never edit it.
- `vera3-deploy` runs `scripts/apply_pending_migrations.sh` after the build and before the new
  containers start. A failed migration stops the release, the old version keeps running.
  Before the first migration it takes and checks a copy of the database; no good copy, no migrations (code 22).
- Rules, marks and the reasons: `vera3/docs/deploy-ops.md`, section «Миграции: учёт и дрейф».

## Steps

1. Take the next free number: `ls vera3/infra/migrations/ | tail`.
2. Write a file that is safe to run twice (`IF NOT EXISTS`, `CREATE OR REPLACE`) and that the
   previous version of the code can live with: a rollback returns the code, not the schema.
3. Add the matching ORM change. `tests/integration/test_migration_chain_pg.py` compares both.
4. Check the marks: `python3 vera3/scripts/migration_scan.py <file>` prints commands that need one.
   - `-- destructive-ok: reason` for a removal of data. Ask the owner before removing data.
   - `-- breaks-previous-ok: reason` for a rename, a type change, `SET NOT NULL`,
     a new `NOT NULL` column without a default, a new `CHECK` or unique index on an existing table,
     `SET SCHEMA`, `DROP FUNCTION`.
   - `-- deferred-until: YYYY-MM-DD` for a long run that needs its own window.
5. Put an index on a large table in a file of its own: `CREATE INDEX CONCURRENTLY IF NOT EXISTS`,
   without `BEGIN` and without its own `lock_timeout`.
6. Ship it with the code in one pull request.

## By hand

Only for a deferred migration or a repair, from the deployed tree and under its real name:

```bash
ssh hetzner-root "bash /var/www/vera3/scripts/apply_migration.sh /var/www/vera3/infra/migrations/NNN_name.sql"
```

Take a checked copy of the database first: the same path with `pre_migration_backup.sh` and the file.
Both scripts take the deploy lock: exit code 15 means that a deploy is running.

Never pipe a file into bare `psql`: it leaves no record, and the next release runs the file again.
The output of `psql` stays on the server in `/var/log/vera3-deploy/`: it can contain table rows, so
do not paste it into a pull request or a CI log.

What is applied: `ssh hetzner-root bash /var/www/vera3/scripts/check_migrations.sh`.
