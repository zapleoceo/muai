"""Служба хоста vera3-ops: закрытый список, одна очередь, имя вызвавшего в журнале."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def ops(monkeypatch):
    if sys.platform == "win32":
        monkeypatch.setitem(sys.modules, "fcntl", SimpleNamespace(flock=lambda *_: None, LOCK_EX=2))
    spec = importlib.util.spec_from_file_location("server_ops", ROOT / "scripts/server_ops.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.calls = []

    def run(argv, timeout=25):
        module.calls.append(argv)
        return 0, "healthy" if "inspect" in argv else "ok"

    monkeypatch.setattr(module, "run", run)
    monkeypatch.setattr(module, "LOCKS", {})
    return module


@pytest.mark.parametrize("name", ["vera3-postgres", "aibroker-redis", "aibroker-pgbouncer", "vera3-prune",
                                  "vera3-mcp; reboot", "--help", None, 1])
def test_only_listed_services_are_touched(ops, tmp_path, name):
    server = ops.Ops(tmp_path)
    for action in ("restart", "logs"):
        with pytest.raises(ops.Refused):
            server.answer({"action": action, "args": {"service": name}})
    assert ops.calls == []


def test_no_database_in_the_closed_list(ops):
    assert not [name for name in ops.PROJECT_OF if any(word in name for word in ("postgres", "redis", "pgbouncer"))]


@pytest.mark.parametrize("action", ["exec", "rm", "", None])
def test_unknown_action_is_refused(ops, tmp_path, action):
    with pytest.raises(ops.Refused):
        ops.Ops(tmp_path).answer({"action": action, "args": {}})


def test_restart_is_checked_and_signed(ops, tmp_path):
    server = ops.Ops(tmp_path)
    job = server.answer({"action": "restart", "args": {"service": "vera3-torrent-search-1"}, "caller": "broker-codex"})
    assert (job["state"], job["caller"], job["output"]) == ("done", "broker-codex", "vera3-torrent-search-1: healthy")
    assert ops.calls[0] == ["docker", "restart", "vera3-torrent-search-1"]
    saved = [json.loads(line) for line in (tmp_path / "jobs.jsonl").read_text().splitlines()]
    assert [row["state"] for row in saved] == ["queued", "running", "done"]
    assert ops.Ops(tmp_path).answer({"action": "jobs"})["jobs"][0]["id"] == job["id"]


def test_dry_run_changes_nothing(ops, tmp_path):
    server = ops.Ops(tmp_path)
    assert server.answer({"action": "restart", "args": {"service": "vera3-mcp", "dry_run": True}})["dry_run"]
    assert server.answer({"action": "rollback", "args": {"dry_run": True}})["dry_run"]
    assert not [argv for argv in ops.calls if "restart" in argv]
    assert ["bash", ops.ROLLBACK, "--list"] in ops.calls
    assert not list(server.queue.jobs)


def test_rollback_waits_for_a_deploy_and_takes_only_a_commit(ops, tmp_path, monkeypatch):
    answers = iter([(15, "busy"), (0, "back")])
    monkeypatch.setattr(ops, "run", lambda argv, timeout=25: next(answers))
    monkeypatch.setattr(ops.time, "sleep", lambda _: None)
    server = ops.Ops(tmp_path)
    assert server.answer({"action": "rollback", "args": {"commit": "abcdef1"}})["state"] == "done"
    for bad in ("--previous", "abc; rm", "HEAD"):
        with pytest.raises(ops.Refused):
            server.answer({"action": "rollback", "args": {"commit": bad}})


def test_a_query_never_reaches_psql_as_its_own_command(ops, monkeypatch):
    seen = []
    monkeypatch.setattr(ops, "run", lambda argv, timeout=25: seen.append(argv) or (0, "[]"))
    assert ops.database({"sql": r"\! id"}) == {"ok": True, "rows": [], "max_rows": 200}
    assert seen[0][-1].startswith("SELECT ") and "vera_office_ro" in seen[0]


def test_an_interrupted_job_is_not_shown_as_running(ops, tmp_path):
    (tmp_path / "jobs.jsonl").write_text(json.dumps({"id": "1", "state": "running"}) + "\n")
    assert ops.Ops(tmp_path).queue.jobs[0]["state"] == "interrupted"
