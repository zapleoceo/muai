"""Exercise the monitor's OOM summary without reading the host journal or sending alerts."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

MONITOR = Path(__file__).resolve().parents[2] / "scripts" / "vera3-monitor.sh"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")


def summary(log: str) -> str:
    return subprocess.run(
        ["bash", MONITOR.as_posix(), "--check-oom"],
        input=log, encoding="utf-8", capture_output=True, check=True,
    ).stdout


def test_reports_kills_without_double_counting_kernel_diagnostics():
    result = summary(
        "oom-kill: constraint=CONSTRAINT_MEMCG\n"
        "Memory cgroup out of memory: Killed process 1234 (<internal name>)\n"
        "oom-kill: constraint=CONSTRAINT_NONE\n"
        "Out of memory: Killed process 5678 (python)\n"
    )
    assert "из-за нехватки памяти (2)." in result
    assert "Из-за лимита памяти группы процессов — 1." in result
    assert "\nПроверьте перезапуски служб" in result
    assert "<internal name>" not in result


def test_keeps_alert_for_kernel_diagnostics_without_a_kill_record():
    assert "нет сведений об остановленных процессах" in summary("oom-kill: constraint=unknown\n")


def test_ignores_unrelated_messages():
    assert summary("python started successfully\n") == ""
