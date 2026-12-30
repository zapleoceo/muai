"""Офис, хаб и Пульт меняются по одному: рядом с основной копией работает запасная новой версии."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

INFRA = Path(__file__).resolve().parents[2] / "infra"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="нужен bash")

_FAKES = """
S="$TEST_STATE"; TARGET_DIR="$S"
SERVICES="${TEST_SERVICES:-mcp dashboard}"
call() { echo "$*" >> "$S/calls"; }
docker() {
    case "$*" in
      "inspect -f {{.Image}}"*) local name="${@: -1}"; [ -f "$S/run-$name" ] || return 1
                                printf '%s\\tcfg\\n' "$(cat "$S/run-$name")" ;;
      "inspect -f {{.Id}}"*) cat "$S/run-${@: -1}" 2>/dev/null ;;
      "image inspect"*) echo new ;;
      "compose config --hash "*) echo "$4 cfg" ;;
      "compose run "*) call "$*"; echo "${TEST_SPARE:-new}" > "$S/run-$7" ;;
      "compose up "*) call "$*"; echo "${TEST_MAIN:-new}" > "$S/run-vera3-${@: -1}" ;;
      "exec "*) [ "$(cat "$S/run-$2" 2>/dev/null)" != broken ] ;;
      "stop "*) ;;
      "rm "*) call "$*"; rm -f "$S/run-$3" ;;
    esac
}
iptables() {
    [ -z "${TEST_NO_IPTABLES:-}" ] || return 1
    local rule="${*:6}"
    if [ "$5" = -I ]; then call "redirect on ${12}"; echo "$rule" >> "$S/nat"
    else grep -qxF -- "$rule" "$S/nat" 2>/dev/null || return 1; call "redirect off ${12}"; rm "$S/nat"; fi
}
private_log() { echo "$S/log-$1"; }
sleep() { :; }
"""


def _run(tmp_path: Path, script: str = "roll_front; rc=$?; wait; exit $rc", **env: str) -> tuple[int, list[str], str]:
    done = subprocess.run(
        ["bash", "-c", f'source "{(INFRA / "deploy_rolling.sh").as_posix()}"\n{_FAKES}\n{script}'],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
        env={**os.environ, "TEST_STATE": tmp_path.as_posix(), "FRONT_SERVICES": "mcp:8007 dashboard:8003",
             "FRONT_READY_S": "0", "FRONT_MIN_FREE_MB": "0", **env})
    calls = tmp_path / "calls"
    return done.returncode, calls.read_text(encoding="utf-8").splitlines() if calls.exists() else [], done.stdout


def _stack(tmp_path: Path, **images: str) -> None:
    for name, image in images.items():
        (tmp_path / f"run-vera3-{name}").write_bytes(f"{image}\n".encode())


def test_a_spare_copy_answers_while_the_main_one_is_replaced(tmp_path):
    _stack(tmp_path, mcp="old", dashboard="new")
    code, calls, out = _run(tmp_path)
    assert code == 0, out
    assert "--name vera3-mcp-spare --publish 127.0.0.1:8107:8000" in calls[0]
    assert calls[1:] == ["redirect on 8007", "compose up -d --no-deps --no-build mcp", "redirect off 8007",
                         "rm -f vera3-mcp-spare"]
    assert not list(tmp_path.glob("run-*-spare"))


def test_a_new_version_that_does_not_answer_leaves_the_old_one_working(tmp_path):
    _stack(tmp_path, mcp="old", dashboard="old")
    code, calls, out = _run(tmp_path, TEST_SPARE="broken")
    assert code == 1 and "основная копия не тронута" in out
    assert not [call for call in calls if call.startswith(("compose up", "redirect"))]
    assert (tmp_path / "run-vera3-mcp").read_text().strip() == "old"


def test_the_spare_copy_answers_until_the_previous_version_is_back(tmp_path):
    _stack(tmp_path, mcp="old", dashboard="new")
    code, calls, _ = _run(tmp_path, TEST_MAIN="broken")
    assert code == 1 and calls[-1] == "compose up -d --no-deps --no-build mcp"
    _stack(tmp_path, mcp="old")
    code, calls, _ = _run(tmp_path, "release_front")
    assert code == 0 and calls[-2:] == ["redirect off 8007", "rm -f vera3-mcp-spare"]


def test_without_iptables_the_replacement_stays_as_before(tmp_path):
    _stack(tmp_path, mcp="old", dashboard="new")
    code, calls, out = _run(tmp_path, TEST_NO_IPTABLES="1")
    assert code == 0 and "обычная замена" in out
    assert not [call for call in calls if call.startswith("compose up")]


def test_low_memory_starts_no_second_copy(tmp_path):
    _stack(tmp_path, mcp="old", dashboard="old")
    code, calls, out = _run(tmp_path, FRONT_MIN_FREE_MB="99999999")
    assert (code, calls) == (0, []) and "замена с перерывом" in out


def test_only_selected_front_service_gets_a_spare(tmp_path):
    _stack(tmp_path, mcp="old", dashboard="old")
    code, calls, out = _run(tmp_path, "roll_front dashboard; rc=$?; wait; exit $rc")
    assert code == 0, out
    assert not any("vera3-mcp" in call or "8007" in call for call in calls)
    assert "compose up -d --no-deps --no-build dashboard" in calls


def test_running_container_removal_is_retried(tmp_path: Path) -> None:
    script = r"""
n=0
docker() {
    call "$*"
    if [[ "$1 $2" == "compose up" ]]; then
        n=$((n + 1))
        if ((n == 1)); then
            echo 'cannot remove container abc: container is running: stop the container before removing'
            return 1
        fi
    fi
}
compose_replace pult-worker
"""
    code, calls, out = _run(tmp_path, script)
    assert code == 0, out
    assert calls == [
        "compose up -d --no-deps --no-build pult-worker",
        "stop vera3-pult-worker",
        "rm -f vera3-pult-worker",
        "compose up -d --no-deps --no-build pult-worker",
    ]
