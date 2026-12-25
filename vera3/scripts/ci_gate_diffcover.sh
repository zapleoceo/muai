#!/usr/bin/env bash
# Покрытие новых и изменённых строк: ci_gate_diffcover.sh BASE.
# Один источник для job `test` (deploy.yml) и scripts/preflight.sh.
# Данные — уже собранный vera3/.coverage (в CI сводка шардов с Postgres),
# тесты здесь не запускаются. Браузерные тесты (console-e2e) покрытие не пишут.
set -uo pipefail

BASE="${1:?usage: ci_gate_diffcover.sh BASE}"
PY="${PY:-python}"
cd "$(dirname "${BASH_SOURCE[0]}")/.."

STATUS=0
# gate ПОРОГ ОТЧЁТ пакет... — порог считается по группе пакетов.
gate() {
  local min="$1" report="$2" include="" pkg
  shift 2
  for pkg in "$@"; do include+="*/$pkg/*,"; done
  echo "--- новые строки, порог ${min}%: $*"
  "$PY" -m coverage xml --include="${include%,}" -o "$report" \
    && "$PY" -m diff_cover.diff_cover_tool "$report" --compare-branch="$BASE" --fail-under="$min" \
    || STATUS=1
}

gate 75 coverage-diffcover.xml shared/vera_shared services/gateway services/media-worker \
  services/brain-search services/mcp services/mcp-hub services/dispatcher
gate 60 coverage-diffcover-60.xml services/dashboard services/bot-telegram services/brain-triage \
  services/ingestor-gmail services/ingestor-slack services/ingestor-telegram
exit "$STATUS"
