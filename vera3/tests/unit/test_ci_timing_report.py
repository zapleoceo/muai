from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from ci_timing_report import Timings, pytest_configure


def test_controller_only(monkeypatch: pytest.MonkeyPatch) -> None:
    config = Mock(spec=["pluginmanager", "workerinput"])
    monkeypatch.setenv("CI_TIMING_REPORT", "times.json")
    pytest_configure(config)
    del config.workerinput
    monkeypatch.delenv("CI_TIMING_REPORT")
    pytest_configure(config)
    config.pluginmanager.register.assert_not_called()
    monkeypatch.setenv("CI_TIMING_REPORT", "times.json")
    pytest_configure(config)
    config.pluginmanager.register.assert_called_once()


def test_interleaved_reports_keep_only_file_totals(tmp_path: Path) -> None:
    target = tmp_path / "times.json"
    plugin = Timings(target)
    nodes = [r"tests\unit\test_x.py::test_a[private]", "tests/unit/test_x.py::test_a[b]",
             "tests/unit/test_x.py::test_skip", "tests/service/test_y.py::test_b",
             "conftest.py::helper", "/home/user/tests/test_z.py::test_z"]
    for phase, seconds in [("setup", 0.5), ("call", 1.0), ("teardown", 0.25)]:
        for node in nodes:
            skipped = "test_skip" in node and phase == "call"
            plugin.pytest_runtest_logreport(Mock(nodeid=node, when=phase, duration=seconds, passed=not skipped))
    plugin.pytest_sessionfinish(pytest.ExitCode.TESTS_FAILED)
    assert not target.exists()
    plugin.pytest_sessionfinish(pytest.ExitCode.OK)
    assert json.loads(target.read_text(encoding="utf-8")) == {
        "tests/unit/test_x.py": 3.5, "tests/service/test_y.py": 1.75,
    }


def test_unwritable_report_is_optional(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    plugin = Timings(tmp_path)
    plugin.seconds["tests/unit/test_x.py"] = 1.0
    plugin.pytest_sessionfinish(pytest.ExitCode.OK)
    assert "Could not write optional CI timings" in caplog.text
