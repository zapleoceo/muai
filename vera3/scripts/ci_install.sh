#!/usr/bin/env bash
# Единственное место со списком зависимостей CI. Режимы:
#   lint — только линтеры/сканеры (job quality, пакеты не нужны);
#   monitor — только pytest для shell-проверок монитора (job quality);
#   test — все пакеты проекта + инструменты покрытия (job test-shard);
#   report — только сводка покрытия и diff-cover (job test, пакеты не нужны);
#   e2e  — дашборд и Chromium (job console-e2e);
#   typecheck — shared + mypy (job typecheck, информационный).
# Раньше список жил в пяти копиях в двух воркфлоу и расходился: vera3-tests.yml
# не ставил ingestor-gmail/slack/trello, а тесты их импортируют.
set -euo pipefail

VULTURE="vulture==2.13"
RUFF="ruff==0.7.4"
DIFF_COVER="diff-cover==9.2.0"
MYPY="mypy"
XDIST="pytest-xdist==3.8.0"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODE="${1:-}"

case "$MODE" in
  lint)
    pip install "$RUFF" "$VULTURE"
    ;;
  monitor)
    pip install 'pytest>=8.0'
    ;;
  test)
    pip install -e "$ROOT/shared[dev]" aiosqlite "$XDIST"
    pip install -e "$ROOT/services/gateway[dev]"
    for svc in dashboard media-worker ingestor-telegram ingestor-gmail \
               ingestor-trello ingestor-slack brain-search bot-telegram mcp mcp-hub dispatcher; do
      pip install -e "$ROOT/services/$svc"
    done
    pip install "$RUFF" "$DIFF_COVER"
    ;;
  report)
    pip install coverage "$DIFF_COVER" "$RUFF"
    ;;
  typecheck)
    pip install -e "$ROOT/shared[dev]" "$MYPY"
    ;;
  e2e)
    pip install -e "$ROOT/shared[dev]" aiosqlite
    pip install -e "$ROOT/services/dashboard" playwright==1.66.0
    # Машина GitHub после старта сама обновляет пакеты: ждём её apt, а не падаем с кодом 100.
    echo 'DPkg::Lock::Timeout "120";' | sudo tee /etc/apt/apt.conf.d/99-ci-lock-wait >/dev/null
    python -m playwright install --with-deps chromium
    ;;
  *)
    echo "usage: ci_install.sh lint|monitor|test|report|typecheck|e2e" >&2
    exit 2
    ;;
esac
