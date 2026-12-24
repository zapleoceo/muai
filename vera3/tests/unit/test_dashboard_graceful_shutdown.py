"""Пульт при остановке доходит до конца lifespan, хотя вкладки держат живой поток."""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = (ROOT / "infra" / "docker-compose.yml").read_text(encoding="utf-8")
DOCKERFILE = (ROOT / "services" / "dashboard" / "Dockerfile").read_text(encoding="utf-8")


def _dashboard_block() -> str:
    m = re.search(r"^  dashboard:\n(.*?)(?=^  \S|\Z)", COMPOSE, re.S | re.M)
    assert m, "сервис dashboard не найден в compose"
    return m.group(1)


def _command() -> list[str]:
    m = re.search(r"^CMD (\[.*\])$", DOCKERFILE, re.M)
    assert m, "CMD не найден в Dockerfile пульта"
    return json.loads(m.group(1))


def test_open_stream_cannot_hold_shutdown() -> None:
    command = _command()
    assert int(command[command.index("--timeout-graceful-shutdown") + 1]) > 0


def test_grace_period_leaves_time_for_background_tasks() -> None:
    command, block = _command(), _dashboard_block()
    drain = int(command[command.index("--timeout-graceful-shutdown") + 1])
    grace = int(re.search(r"stop_grace_period:\s*(\d+)s", block).group(1))
    assert grace >= drain + 15


def test_compose_keeps_the_image_command() -> None:
    block = _dashboard_block()
    assert "stop_signal: SIGTERM" in block
    assert not re.search(r"^    command:", block, re.M)
