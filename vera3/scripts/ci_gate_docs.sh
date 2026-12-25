#!/usr/bin/env bash
# Docs-гейт: код в vera3/services|shared без правки vera3/docs блокирует пуш.
# Сверх того новый инструмент MCP, переменная окружения и таблица должны быть
# названы в vera3/docs. Единый источник для job `docs` (deploy.yml) и scripts/preflight.sh.
# usage: ci_gate_docs.sh BASE HEAD
set -euo pipefail
BASE="${1:?BASE}"; HEAD="${2:?HEAD}"
CHANGED="$(git diff --name-only "$BASE" "$HEAD")"
echo "changed files:"; echo "$CHANGED"

if git log --format=%B "${BASE}..${HEAD}" 2>/dev/null | grep -iF "docs-not-needed" >/dev/null; then
  echo "::notice::'docs-not-needed' marker found, skipping docs gate"
  exit 0
fi

CODE_PY=('vera3/services/**/*.py' 'vera3/shared/**/*.py')
TOOL_FILES=('vera3/services/mcp/src/vera_mcp/*tools*.py' 'vera3/services/mcp-hub/src/vera_hub/*tools*.py')
MIGRATIONS=('vera3/infra/migrations/*.sql')
COMPOSE=('vera3/infra/docker-compose.yml')

# Добавленные строки диффа без заголовков файлов.
added() { git diff "$BASE" "$HEAD" -- "$@" | grep -E '^\+' | grep -vE '^\+\+\+ (b/|/dev/null)' || true; }
# Имя считается описанным, если оно есть словом в любом файле vera3/docs.
missing() { ! grep -rqwF -- "$1" vera3/docs/ 2>/dev/null; }

TOOLS="$(added "${TOOL_FILES[@]}" | sed -nE 's/^\+(async )?def ([a-z][a-z0-9_]*)\(.*/\2/p' | sort -u)"
ENV_PY="$(added "${CODE_PY[@]}" \
  | grep -oE "(environ\.get\(|environ\[|getenv\(|flags\.(on|mode)\()[[:space:]]*[\"'][A-Z][A-Z0-9_]{2,}[\"']" \
  | grep -oE "[A-Z][A-Z0-9_]{2,}" || true)"
ENV_COMPOSE="$(added "${COMPOSE[@]}" | sed -nE 's/^\+[[:space:]]+([A-Z][A-Z0-9_]{2,}):.*/\1/p')"
ENVS="$(printf '%s\n' $ENV_PY $ENV_COMPOSE | grep -v '^$' | sort -u || true)"
TABLES="$( { added "${MIGRATIONS[@]}" | grep -ioE 'create table (if not exists )?[a-z_][a-z0-9_]*' \
               | awk '{print tolower($NF)}' || true
             added "${CODE_PY[@]}" \
               | sed -nE "s/^\+[[:space:]]*__tablename__[[:space:]]*=[[:space:]]*[\"']([a-z_][a-z0-9_]*)[\"'].*/\1/p"
           } | grep -v '^$' | sort -u || true)"

fail=0
CODE="$(echo "$CHANGED" | grep -E '^vera3/(services|shared)/' || true)"
DOCS="$(echo "$CHANGED" | grep -E '^vera3/docs/' || true)"
if [ -n "$CODE" ] && [ -z "$DOCS" ]; then
  echo "::error::Code changed in vera3/services or vera3/shared but vera3/docs was not updated."
  fail=1
fi
for name in $TOOLS; do
  # Перенос существующего инструмента между файлами — не новый инструмент.
  git grep -qE -- "def $name\(" "$BASE" -- "${TOOL_FILES[@]}" 2>/dev/null && continue
  if missing "$name"; then
    echo "::error::New MCP tool '$name' is not mentioned in vera3/docs/"
    fail=1
  fi
done
for name in $ENVS; do
  git grep -qwF -- "$name" "$BASE" -- vera3/services vera3/shared vera3/infra 2>/dev/null && continue
  if missing "$name"; then
    echo "::error::New environment variable '$name' is not mentioned in vera3/docs/"
    fail=1
  fi
done
for name in $TABLES; do
  git grep -qiE -- "(create table (if not exists )?|__tablename__ *= *.)$name([^a-z0-9_]|\$)" "$BASE" \
    -- vera3/infra/migrations vera3/shared vera3/services 2>/dev/null && continue
  if missing "$name"; then
    echo "::error::New table '$name' is not mentioned in vera3/docs/"
    fail=1
  fi
done
if [ "$fail" -ne 0 ]; then
  echo "Update the relevant doc (flags.md, domain-model.md, the service doc)"
  echo "OR add 'docs-not-needed' to a commit message."
  exit 1
fi
echo "docs gate passed"
