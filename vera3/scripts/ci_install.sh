#!/usr/bin/env bash
# Единственное место со списком зависимостей CI. Режимы:
#   tools — ruff и vulture тех же версий в кэш пользователя, печатает папку (preflight.sh);
#   lint — только линтеры/сканеры (job quality, пакеты не нужны);
#   monitor — только pytest для shell-проверок монитора (job quality);
#   test — все пакеты проекта + инструменты покрытия (job test-shard);
#   report — только сводка покрытия и diff-cover (job test, пакеты не нужны);
#   e2e  — дашборд и Chromium (job console-e2e);
#   e2e-packages — то же без Chromium (job collect);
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
TEST_PINS="scripts/ci_constraints.txt"

# Версии те же, что в образах (docs/pinned-versions.md). Пути от vera3: pip читает их из PIP_CONSTRAINT.
use_pins() {
  cd "$ROOT"
  export PIP_CONSTRAINT="$*"
}

# Пакет без закреплённой версии роняет установку в CI. Локально окружение бывает шире.
check_pins() {
  [ -z "${CI:-}" ] || python scripts/ci_check_pins.py $PIP_CONSTRAINT
}

case "$MODE" in
  tools)
    DIR="${XDG_CACHE_HOME:-$HOME/.cache}/vera-ci/${RUFF/==/-}_${VULTURE/==/-}"
    if [ ! -d "$DIR" ]; then
      timeout 150 "${PY:-python}" -m pip install -q --disable-pip-version-check --target "$DIR.$$" "$RUFF" "$VULTURE" >&2 \
        || { rm -rf "$DIR.$$"; exit 1; }
      mv -T "$DIR.$$" "$DIR" 2>/dev/null || rm -rf "$DIR.$$"  # другой запуск успел раньше
    fi
    (cd "$DIR" && pwd)  # на Windows без буквы диска: двоеточие ломает PATH
    ;;
  lint)
    pip install "$RUFF" "$VULTURE"
    ;;
  monitor)
    use_pins "$TEST_PINS"
    pip install 'pytest>=8.0'
    ;;
  test)
    use_pins shared/constraints/default.txt "$TEST_PINS"
    # Resolve the same pinned environment once instead of starting pip for each service.
    packages=(-e "$ROOT/shared[dev]" aiosqlite "$XDIST" -e "$ROOT/services/gateway[dev]")
    for svc in dashboard media-worker ingestor-telegram ingestor-gmail \
               ingestor-slack brain-search brain-triage bot-telegram mcp mcp-hub dispatcher; do
      packages+=(-e "$ROOT/services/$svc")
    done
    pip install "${packages[@]}" "$RUFF" "$DIFF_COVER"
    check_pins
    ;;
  report)
    use_pins shared/constraints/default.txt "$TEST_PINS"
    pip install coverage "$DIFF_COVER" "$RUFF"
    check_pins
    ;;
  typecheck)
    use_pins shared/constraints/default.txt "$TEST_PINS"
    pip install -e "$ROOT/shared[dev]" "$MYPY"
    check_pins
    ;;
  e2e|e2e-packages)
    use_pins shared/constraints/default.txt "$TEST_PINS"
    pip install -e "$ROOT/shared[dev]" aiosqlite -e "$ROOT/services/dashboard" playwright==1.66.0
    check_pins
    [ "$MODE" = e2e ] || exit 0
    # Без --with-deps: библиотеки Chromium на образе GitHub уже есть, а apt доустанавливал только
    # шрифты чужих языков, и медленное зеркало Ubuntu растягивало установку с 40 с до 4 минут.
    python -m playwright install chromium
    ;;
  *)
    echo "usage: ci_install.sh tools|lint|monitor|test|report|typecheck|e2e|e2e-packages" >&2
    exit 2
    ;;
esac
