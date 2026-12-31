#!/usr/bin/env bash
# Начало облачной сессии: Postgres для тестов и пакеты из этой копии репозитория.
# Повторный запуск безопасен. Печатает строки, которые нужны перед pytest.
set -euo pipefail

VERA3="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV=/opt/vera-venv
[ -x "$VENV/bin/uv" ] || bash "$VERA3/scripts/cloud_setup.sh"

service postgresql start >/dev/null
for _ in $(seq 30); do pg_isready -q -h localhost && break; sleep 1; done
sql() { (cd / && runuser -u postgres -- psql -qtAX "$@"); }
[ "$(sql -c "SELECT 1 FROM pg_roles WHERE rolname='vera'")" = 1 ] \
  || sql -c "CREATE ROLE vera SUPERUSER LOGIN PASSWORD 'test'"
[ "$(sql -c "SELECT 1 FROM pg_database WHERE datname='vera_test'")" = 1 ] \
  || sql -c "CREATE DATABASE vera_test OWNER vera TEMPLATE template0 ENCODING 'UTF8' LC_COLLATE 'C.UTF-8' LC_CTYPE 'C.UTF-8'"
sql -d vera_test -c "CREATE EXTENSION IF NOT EXISTS vector" 2>/dev/null

# Пакеты установлены из копии, взятой при создании среды: переключаем на текущую.
cd "$VERA3"
editable=()
for project in shared services/*/; do
  [ ! -f "$project/pyproject.toml" ] || editable+=(-e "$project")
done
"$VENV/bin/uv" pip install -q --python "$VENV/bin/python" --no-deps "${editable[@]}"

cat <<'TEXT'
export PATH=/opt/vera-venv/bin:$PATH RUN_INTEGRATION_TESTS=1 TEST_DATABASE_URL=postgresql+asyncpg://vera:test@localhost:5432/vera_test
TEXT
