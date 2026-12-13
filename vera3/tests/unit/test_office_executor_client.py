"""Клиент исполнителя Офиса: регистрация, ответ на пробы, resume, уход в offline."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import office_executor_client as oec  # noqa: E402
from room_mcp_client import ToolError  # noqa: E402


class Server:
    def __init__(self, *, stale_resume: bool = False) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.stale_resume, self.issued, self.lost = stale_resume, 0, False

    def __call__(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, arguments))
        if name == "room_instance_hello":
            if arguments.get("resume") and self.stale_resume:
                raise ToolError("instance handle is stale")
            self.issued += 1
            return {"instance": f"li_{self.issued}~s"}
        if name == "office_hello":
            return {"status": "enrolling"}
        if name == "office_wait":
            if self.lost:
                self.lost = False
                raise ToolError("instance handle is stale")
            return {"probes": [{"probe_id": "pr_1", "challenge": "c-1"}], "status": "enrolling",
                    "ready_until": None}
        if name == "office_probe_result":
            return {"passed": arguments["answer"] == "c-1", "status": "ready",
                    "current_status": "ready", "current_ready_until": "2026-12-13T01:00:00+00:00"}
        return {"status": arguments.get("status")}


def _client(server: Server, tmp_path: Path) -> oec.Client:
    return oec.Client(server, projects=["Vera"], machine="acer", max_parallel=2,
                      state=tmp_path / "office_executor.json")


def _names(server: Server) -> list[str]:
    return [name for name, _ in server.calls]


def test_beat_enrolls_and_echoes_the_probe(tmp_path) -> None:
    server = Server()
    state = _client(server, tmp_path).beat()
    assert _names(server) == ["room_instance_hello", "office_hello", "office_wait",
                              "office_probe_result"]
    hello = server.calls[1][1]
    assert (hello["instance"], hello["projects_available"], hello["max_parallel"],
            hello["machine"]) == ("li_1~s", ["Vera"], 2, "acer")
    assert server.calls[3][1]["answer"] == "c-1"
    assert (state["status"], state["ready_until"]) == ("ready", "2026-12-13T01:00:00+00:00")


def test_saved_handle_is_resumed_and_a_stale_one_replaced(tmp_path) -> None:
    first = Server()
    _client(first, tmp_path).enroll()
    second = Server()
    _client(second, tmp_path).enroll()
    assert second.calls[0][1]["resume"] == "li_1~s"
    stale = Server(stale_resume=True)
    client = _client(stale, tmp_path)
    client.enroll()
    assert [a.get("resume") for n, a in stale.calls if n == "room_instance_hello"] == [
        "li_1~s", None]
    assert client.instance == "li_1~s"


def test_lost_instance_during_wait_re_enrolls(tmp_path) -> None:
    server = Server()
    client = _client(server, tmp_path)
    client.enroll()
    server.lost = True
    client.beat()
    assert _names(server).count("office_hello") == 2


def test_run_goes_offline_when_it_stops(tmp_path) -> None:
    server = Server()
    sleeps: list[float] = []
    oec.run(_client(server, tmp_path), 60, sleep=sleeps.append, beats=2)
    assert sleeps == [60, 60]
    assert server.calls[-1] == ("office_state", {"instance": "li_1~s", "status": "offline"})


def test_refused_tools_exit_with_code_2(tmp_path, monkeypatch, capsys) -> None:
    def refuse(*_a, **_k):
        raise ToolError("office executor tools are not enabled for claude")

    monkeypatch.setenv("ROOM_MCP_TOKEN", "t" * 40)
    monkeypatch.setattr(oec, "call_tool", refuse)
    monkeypatch.setattr(oec, "STATE_FILE", tmp_path / "s.json")
    assert oec.main(["once", "--projects", "Vera"]) == 2
    assert "not enabled" in capsys.readouterr().err


@pytest.mark.parametrize("raw", ["", " , "])
def test_empty_project_claim_is_allowed(tmp_path, raw, monkeypatch) -> None:
    monkeypatch.setenv("ROOM_MCP_TOKEN", "t" * 40)
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(oec, "call_tool", lambda u, t, n, a: seen.append(a) or (
        {"instance": "li_9~s"} if n == "room_instance_hello" else {"probes": []}))
    monkeypatch.setattr(oec, "STATE_FILE", tmp_path / "s.json")
    assert oec.main(["once", "--projects", raw]) == 0
    assert seen[1]["projects_available"] == []
