"""deploy.sh verify_containers: разовые контейнеры `compose run` — не сервисы.

04.10.2026 идущий бэкфилл (`docker compose run … brain-triage`, образ прошлой
сборки) забраковал выкладку кодом 12, хотя все сервисы уже были на свежих
образах. Функция гоняется по-настоящему в bash, docker подменён.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / "infra" / "deploy.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="нужен bash")

_STUB = r"""#!/bin/bash
# compose ps: сервис + разовый контейнер; inspect: метка oneoff и образы.
if [ "$1" = "compose" ] && [ "$2" = "ps" ]; then
  printf 'brain-triage\tvera3-brain-triage-1\trunning\timg\n'
  printf 'brain-triage\tvera3-brain-triage-run-abc\trunning\timg\n'
  exit 0
fi
args="$*"
case "$args" in
  *com.docker.compose.oneoff*vera3-brain-triage-run-abc*) echo True ;;
  *com.docker.compose.oneoff*) echo False ;;
  *"{{.Config.Image}}"*) echo vera3-brain-triage:latest ;;
  *"image inspect"*) echo sha256:NEW0000000000000000000000000 ;;
  *"{{.Image}}"*vera3-brain-triage-run-abc*) echo sha256:OLD0000000000000000000000000 ;;
  *"{{.Image}}"*) echo sha256:NEW0000000000000000000000000 ;;
  *Health*) echo healthy ;;
esac
exit 0
"""


def _run_verify(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "docker").write_bytes(_STUB.encode())
    (bindir / "docker").chmod(0o755)
    infra = tmp_path / "infra"
    infra.mkdir()
    env = dict(os.environ)
    env["PATH"] = f"{bindir.as_posix()}{os.pathsep}{env['PATH']}"
    env["TARGET_DIR"] = tmp_path.as_posix()
    script = f'source "{DEPLOY.as_posix()}"; verify_containers'
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                          encoding="utf-8", env=env, timeout=60)


def test_oneoff_run_container_on_old_image_does_not_fail_the_deploy(tmp_path):
    done = _run_verify(tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "пропуск vera3-brain-triage-run-abc" in done.stdout
    assert "проверено контейнеров: 1, проблем: 0" in done.stdout


def test_sourcing_deploy_does_not_run_main(tmp_path):
    done = subprocess.run(["bash", "-c", f'source "{DEPLOY.as_posix()}"; echo sourced'],
                          capture_output=True, text=True, encoding="utf-8", timeout=60,
                          env={**os.environ, "TARGET_DIR": tmp_path.as_posix()})
    assert done.stdout.strip() == "sourced"


def _cleanup(tmp_path, gib: int, call: str = "collect_garbage", **env: str) -> tuple[list[str], str]:
    """`freed` — сколько ГБ освобождает уборка с этим сроком, `BUSY` — замок держит Брокер."""
    commands, broker = tmp_path / "docker.txt", tmp_path / "broker"
    broker.mkdir()
    script = r'''
source "$1"
commands=$2
echo "$3" > "$2.gib"
df() { printf 'Avail\n %s\n' "$(($(cat "$commands.gib") * 1024 ** 3))"; }
docker() {
    printf '%s\n' "$*" >> "$commands"
    [ -z "${FAIL:-}" ] || { echo "no space left"; return 1; }
    [[ "$*" != *until=20m* ]] || echo 13 > "$commands.gib"
    echo "Total reclaimed space: 1GB"
}
flock() { echo "lock wait $4" >> "$commands"; [ -z "${BUSY:-}" ] || return 75; shift 5; "$@"; }
''' + call
    done = subprocess.run(["bash", "-c", script, "deploy-cleanup", DEPLOY.as_posix(), commands.as_posix(), str(gib)],
                          capture_output=True, text=True, encoding="utf-8", timeout=20,
                          env={**os.environ, "BROKER_LOCK": (broker / "lock").as_posix(), **env})
    assert done.returncode == 0, done.stdout + done.stderr
    return commands.read_text(encoding="utf-8").splitlines(), done.stdout


_ALWAYS = ["image prune -f", "builder prune -f --filter until=24h"]
_OLD = "builder prune --all --filter until=2h --keep-storage 4GB --force"
_YOUNG = "builder prune --all --filter until=20m --keep-storage 4GB --force"


@pytest.mark.parametrize(("gib", "expected"), [
    (15, _ALWAYS), (12, [*_ALWAYS, "lock wait 0", _OLD]),
    (8, [*_ALWAYS, "lock wait 0", _OLD, "lock wait 0", _YOUNG])])
def test_the_less_space_is_left_the_younger_cache_is_removed(tmp_path, gib, expected):
    calls, out = _cleanup(tmp_path, gib)
    assert calls == expected
    assert "кэш сборки старше 24h: Total reclaimed space: 1GB" in out


def test_a_build_goes_on_when_the_young_cache_gave_enough_space(tmp_path):
    calls, out = _cleanup(tmp_path, 8, "enough_space")
    assert "lock wait 180" in calls and "свободно 13.00 ГБ" in out


@pytest.mark.parametrize(("fault", "said"), [
    ("BUSY", "не чищен, замок держит выкладка Брокера"), ("FAIL", "не чищен, код 1: no space left")])
def test_the_log_says_why_the_cache_was_not_removed(tmp_path, fault, said):
    _, out = _cleanup(tmp_path, 8, **{fault: "1"})
    assert f"кэш сборки старше 20m: {said}" in out
