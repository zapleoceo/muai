"""Ход не переживает слушателя, а чужой процесс слушатель не завершает."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import room_guard as guard  # noqa: E402
import room_turn as turn  # noqa: E402

SLEEPER = [sys.executable, "-c", "import time; time.sleep(120)"]
posix = pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
windows = pytest.mark.skipif(os.name != "nt", reason="Windows Job Object")


@posix
def test_only_the_recorded_process_is_stopped() -> None:
    child = subprocess.Popen(SLEEPER, start_new_session=True)
    try:
        record = guard.identify(child.pid)
        assert record is not None
        assert not guard.reap({**record, "started": "Mon Jan  1 00:00:00 2001"})
        assert child.poll() is None
        assert guard.reap(record, lambda _s: child.poll())
        assert child.wait(10) != 0
        assert not guard.reap(record)
    finally:
        child.kill()
        child.wait(10)


@posix
def test_process_outside_its_own_group_is_left_alone() -> None:
    child = subprocess.Popen(SLEEPER)
    try:
        assert not guard.reap(guard.identify(child.pid)) and child.poll() is None
    finally:
        child.kill()
        child.wait(10)


@pytest.mark.parametrize("record", [None, {}, {"pid": 1, "started": "x"}, {"pid": "7", "started": "x"},
                                    {"pid": 7}])
def test_incomplete_record_stops_nothing(monkeypatch, record) -> None:
    monkeypatch.setattr(guard.os, "killpg", lambda *_args: pytest.fail("must not kill"), raising=False)
    assert not guard.reap(record)


@posix
def test_background_leftovers_end_with_the_turn(tmp_path) -> None:
    script = ("import pathlib, subprocess, sys; "
              "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']); "
              "pathlib.Path('pid').write_text(str(p.pid))")
    assert turn.run_turn([sys.executable, "-c", script], "", tmp_path, 60).code == 0
    pid = int((tmp_path / "pid").read_text())
    for _ in range(50):
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True,
                               check=False).stdout.strip()
        if not state or state.startswith("Z"):
            return
        time.sleep(0.1)
    pytest.fail("a leftover process is still running")


def test_turn_that_does_not_stop_is_a_guard_error() -> None:
    class Stuck:
        pid = 4242

        def poll(self) -> None:
            return None

        def kill(self) -> None:
            return None

        def wait(self, timeout: float) -> int:
            raise subprocess.TimeoutExpired("cli", timeout)

    class FakeJob:
        closed = False

        def kill(self) -> None:
            return None

        def close(self) -> None:
            self.closed = True

    job = FakeJob()
    with pytest.raises(guard.GuardError):
        turn._stop(Stuck(), job)  # type: ignore[arg-type]
    assert job.closed


@windows
def test_children_die_with_a_killed_listener() -> None:
    script = (f"import sys; sys.path.insert(0, {str(SCRIPTS)!r})\n"
              "import subprocess, time, room_guard\n"
              "room_guard.adopt_children()\n"
              f"child = subprocess.Popen({SLEEPER!r})\n"
              "print(child.pid, flush=True)\n"
              "time.sleep(120)\n")
    listener = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
    assert listener.stdout is not None
    pid = listener.stdout.readline().strip()
    listener.kill()
    listener.wait(10)
    for _ in range(50):
        listed = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True,
                                text=True, check=False).stdout
        if pid not in listed:
            return
        time.sleep(0.1)
    pytest.fail("the turn survived its listener")
