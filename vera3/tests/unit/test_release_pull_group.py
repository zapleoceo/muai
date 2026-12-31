"""Скачивание образов без реестра, токена и Docker."""
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(not shutil.which("bash"), reason="нужен bash")
@pytest.mark.parametrize("fail", ["once", "always"])
def test_download_waits_for_peers_and_stops_before_next_group(tmp_path, fail):
    script = Path(__file__).resolve().parents[2] / "infra/deploy.sh"
    harness = r"""
source "$1"
MODE=$2
set -eu
REGISTRY_TOKEN=
IMAGE=local
sleep() { :; }
docker() {
    local name=${3#local:}
    echo "$name" >> calls
    echo "$DOCKER_CONFIG" > config
    if [[ $name == a-sha ]]; then
        if [[ $1 != pull || $MODE == always || ! -f retry ]]; then
            touch retry
            return 1
        fi
    fi
    test -d "$DOCKER_CONFIG" || return 1
    touch "$name"
}
download_images sha $'a\nb\nc\nd'
"""
    result = subprocess.run(
        ["bash", "-c", harness, "test", script.as_posix(), fail],
        check=False, cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=15,
    )
    assert result.returncode == int(fail == "always"), result.stderr
    calls = (tmp_path / "calls").read_text().splitlines()
    assert calls.count("a-sha") == (5 if fail == "always" else 2)
    assert calls.count("b-sha") == calls.count("c-sha") == 1
    assert calls.count("d-sha") == int(fail == "once")
    assert all((tmp_path / f"{name}-sha").exists() for name in ("b", "c"))
    assert subprocess.run(["bash", "-c", 'test ! -d "$(cat config)"'], check=False, cwd=tmp_path).returncode == 0
