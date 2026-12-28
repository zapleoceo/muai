"""Optional per-file timings from all pytest workers, written by the controller."""
from __future__ import annotations

import json
import logging
import os
import re
from collections import Counter
from pathlib import Path

import pytest


def pytest_configure(config: pytest.Config) -> None:
    path = os.environ.get("CI_TIMING_REPORT")
    if path and not hasattr(config, "workerinput"):
        config.pluginmanager.register(Timings(Path(path)))


class Timings:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.seconds: Counter[str] = Counter()
        self.pending: dict[str, float | None] = {}

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        key = report.nodeid
        filename = key.partition("::")[0].replace("\\", "/")
        if not re.fullmatch(r"tests/(?:\w+/)*test_\w+\.py", filename):
            return
        # A skip during call also invalidates time already spent on setup.
        elapsed = self.pending.get(key, 0.0)
        if not report.passed or elapsed is None:
            elapsed = None
        else:
            elapsed += report.duration
        if report.when == "teardown":
            self.pending.pop(key, None)
            if elapsed is not None:
                self.seconds[filename] += elapsed
        else:
            self.pending[key] = elapsed

    def pytest_sessionfinish(self, exitstatus: int) -> None:
        if exitstatus == pytest.ExitCode.OK and self.seconds:
            try:
                self.path.write_text(json.dumps(self.seconds, sort_keys=True), encoding="utf-8")
            except (OSError, ValueError):
                logging.getLogger(__name__).warning("Could not write optional CI timings")
