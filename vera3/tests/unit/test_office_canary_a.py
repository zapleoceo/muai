"""Канарейка A (Dot room #8903): клиент принимает офер только при свежем маяке живой сессии
с рабочим деревом по проекту; после accept — подхват сессией (rebind) или fenced release."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import executor_sessions as sessions  # noqa: E402
import office_session_wait  # noqa: E402
from executor_offers import OfferHandler  # noqa: E402
from room_mcp_client import ToolError  # noqa: E402

OFFER = {"offer_id": "of_1", "offer_epoch": 1, "expires_at": "2026-12-13T12:00:05"}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    work.mkdir()
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    return work


def _beacon(root: Path, workspace: Path, *, projects=("Office",), age: float = 0.0,
            pid: int | None = None, now: float = 1000.0) -> None:
    sessions.write_beacon(sessions.Beacon("s1", str(workspace), tuple(projects),
                                          pid or os.getpid(), now - age), root)


def test_only_a_fresh_live_session_with_a_worktree_of_the_project_counts(tmp_path, repo):
    root = tmp_path / "sessions"
    _beacon(root, repo)
    assert sessions.fresh_session_for("office", root, now=1000.0).session == "s1"
    assert sessions.fresh_session_for("SIM", root, now=1000.0) is None
    assert sessions.fresh_session_for(None, root, now=1000.0) is None
    _beacon(root, repo, age=sessions.BEACON_TTL_S + 1)
    assert sessions.fresh_session_for("Office", root, now=1000.0) is None
    _beacon(root, repo, pid=2 ** 22 + 7)
    assert sessions.fresh_session_for("Office", root, now=1000.0) is None
    sub = repo / "sub"
    sub.mkdir()
    _beacon(root, sub)
    assert sessions.fresh_session_for("Office", root, now=1000.0) is None
    _beacon(root, tmp_path / "missing")
    assert sessions.fresh_session_for("Office", root, now=1000.0) is None


def test_a_session_with_a_pending_task_is_not_offered_again(tmp_path, repo):
    root = tmp_path / "sessions"
    _beacon(root, repo)
    sessions.hand_over("s1", {"task_id": "t0"}, root)
    assert sessions.fresh_session_for("Office", root, now=1000.0) is None
    assert sessions.take_task("s1", root) == {"task_id": "t0"}
    assert sessions.fresh_session_for("Office", root, now=1000.0) is not None


def test_session_wait_wakes_on_a_handed_task_and_cleans_its_beacon(tmp_path, repo):
    root = tmp_path / "sessions"
    clock = iter(range(100, 10_000, 10))
    beats = []

    def sleep(_s: float) -> None:
        beats.append(sessions.beacon_path("s1", root).exists())
        sessions.hand_over("s1", {"task_id": "t1", "fencing_token": 3}, root)

    task = office_session_wait.wait("s1", str(repo), ("Office",), 3600, root=root,
                                    clock=lambda: float(next(clock)), sleep=sleep)
    assert task == {"task_id": "t1", "fencing_token": 3} and beats == [True]
    assert not sessions.beacon_path("s1", root).exists()
    assert office_session_wait.wait("s1", str(repo), ("Office",), 0, root=root) is None


class Server:
    def __init__(self, *, rebind_after: int | None = 1, accept_error: str | None = None,
                 project: str = "Office"):
        self.project = project
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.history_calls = 0
        self.rebind_after, self.accept_error = rebind_after, accept_error

    def __call__(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, arguments))
        if name == "office_accept":
            if self.accept_error:
                raise ToolError(f"Error executing tool office_accept: {self.accept_error}")
            return {"task_id": "t1", "fencing_token": 5, "instance_id": "li_c", "epoch": 1,
                    "project": self.project, "title": "задача"}
        if name == "room_task_history":
            self.history_calls += 1
            done = self.rebind_after is not None and self.history_calls > self.rebind_after
            return {"events": [{"kind": "rebind", "data": {"from_instance": "li_c"}}]
                    if done else [{"kind": "offer_accepted", "data": {}}]}
        return {"ok": True}


def _handler(server: Server, root: Path) -> OfferHandler:
    clock = iter(range(0, 10_000, 5))
    return OfferHandler(server, root=root, clock=lambda: float(next(clock)),
                        sleep=lambda _s: None)


def test_no_live_session_declines_busy_without_accepting(tmp_path):
    server = Server()
    assert _handler(server, tmp_path).handle("li_c~s", OFFER) == "declined_no_session"
    assert server.calls == [("office_decline", {"instance": "li_c~s", "offer_id": "of_1",
                                                "offer_epoch": 1, "reason": "busy"})]


def test_accepted_task_is_handed_over_and_picked_up(tmp_path, repo, monkeypatch):
    monkeypatch.setattr(sessions.time, "time", lambda: 1000.0)
    _beacon(tmp_path, repo)
    server = Server(rebind_after=1)
    assert _handler(server, tmp_path).handle("li_c~s", OFFER) == "picked_up"
    assert sessions.take_task("s1", tmp_path)["fencing_token"] == 5
    assert "room_task_release" not in [n for n, _ in server.calls]


def test_no_pickup_releases_the_task_with_its_fencing(tmp_path, repo, monkeypatch):
    monkeypatch.setattr(sessions.time, "time", lambda: 1000.0)
    _beacon(tmp_path, repo)
    server = Server(rebind_after=None)
    assert _handler(server, tmp_path).handle("li_c~s", OFFER) == "released_no_pickup"
    assert server.calls[-1] == ("room_task_release", {
        "task_id": "t1", "fencing_token": 5, "instance": "li_c~s", "status": "open",
        "note": "office canary: no session pickup"})
    assert sessions.take_task("s1", tmp_path) is None


@pytest.mark.parametrize(("error", "code"), [("offer_lost: x", "offer_lost"),
                                             ("not_allowed: x", "not_allowed"),
                                             ("", "offer_lost")])
def test_refused_accept_hands_nothing_over(tmp_path, repo, monkeypatch, error, code):
    monkeypatch.setattr(sessions.time, "time", lambda: 1000.0)
    _beacon(tmp_path, repo)
    server = Server(accept_error=error or "Error executing tool office_accept")
    assert _handler(server, tmp_path).handle("li_c~s", OFFER) == code
    assert sessions.take_task("s1", tmp_path) is None


def test_accepted_task_of_a_project_without_a_live_session_goes_back(tmp_path, repo,
                                                                     monkeypatch):
    monkeypatch.setattr(sessions.time, "time", lambda: 1000.0)
    _beacon(tmp_path, repo, projects=("SIM",))
    server = Server(project="Office")
    assert _handler(server, tmp_path).handle("li_c~s", OFFER) == "released_no_session"
    assert server.calls[-1][0] == "room_task_release"
    assert server.calls[-1][1]["fencing_token"] == 5
    assert sessions.take_task("s1", tmp_path) is None


@pytest.mark.skipif(os.name != "nt", reason="tasklist есть только в Windows")
def test_a_process_list_in_another_encoding_is_read(monkeypatch):
    run = subprocess.run
    listing = "import sys; sys.stdout.buffer.write(b'\\x81\\xff.exe 4242')"
    monkeypatch.setattr(sessions.subprocess, "run", lambda _, **how: run([sys.executable, "-c", listing], **how))
    assert sessions._pid_alive(4242)
    assert not sessions._pid_alive(77)
