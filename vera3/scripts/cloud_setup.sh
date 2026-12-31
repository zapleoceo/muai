#!/usr/bin/env bash
# Облачная среда разработчика (Ubuntu 24.04, root): Python 3.12, пакеты vera3, Postgres 16
# с pgvector, Chromium, gh. Поставщику всё равно, какой агент внутри. Срок — 5 минут: дольше
# Claude среду не кэширует. Службы и привязка к своей копии репозитория — cloud_start.sh.
set -euo pipefail

VERA3="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV=/opt/vera-venv
export DEBIAN_FRONTEND=noninteractive PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_ROOT_USER_ACTION=ignore

system() {
  apt-get update -qq || true  # чужой недоступный источник в образе не должен ронять установку
  apt-get install -y -qq --no-install-recommends ca-certificates curl git libatomic1 python3.12 python3.12-venv >/dev/null
  # В Ubuntu 24.04 pgvector 0.6, а halfvec нужен 0.7+: берём из репозитория PostgreSQL.
  curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc -o /usr/share/keyrings/pgdg.asc
  echo "deb [signed-by=/usr/share/keyrings/pgdg.asc] https://apt.postgresql.org/pub/repos/apt noble-pgdg main" \
    > /etc/apt/sources.list.d/vera-pgdg.list
  apt-get update -qq || true
  apt-get install -y -qq --no-install-recommends postgresql-16 postgresql-16-pgvector >/dev/null
  command -v gh >/dev/null || apt-get install -y -qq --no-install-recommends gh >/dev/null
}

packages() {
  python3.12 -m venv "$VENV"
  export PATH="$VENV/bin:$PATH"
  bash "$VERA3/scripts/ci_install.sh" test >/dev/null
  bash "$VERA3/scripts/ci_install.sh" e2e >/dev/null  # здесь же Chromium
  pip install -q uv
  # В готовых образах библиотеки Chromium уже есть; медленный apt нужен только там, где их нет.
  python "$VERA3/scripts/cloud_browser_check.py" 2>/dev/null \
    || python -m playwright install-deps chromium >/dev/null
}

system
packages
python3.12 --version
echo "Среда готова за ${SECONDS} с. В каждой сессии: bash vera3/scripts/cloud_start.sh"
