"""Хуки присутствия на компьютере: что уходит, когда и как они ставятся."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import office_presence as hook
import office_presence_install as install
import office_presence_state as state
import office_presence_watch as watch

IDENT = "li_0123456789abcdef"
REPLY = json.dumps({"instance": f"{IDENT}~SECRET", "rules": "текст правил"})


def _event(name: str, session: str = "s1", **more) -> dict:
    return {"kind": "claude", "session": session, "agent": None, "event": name, "instance": None, "folder": None, **more}


def _session_file(folder: Path, status: str, session: str = "s1", pid: int | None = None) -> None:
    (folder / "sessions").mkdir(parents=True, exist_ok=True)
    (folder / "sessions" / "1.json").write_text(json.dumps(
        {"pid": pid or os.getpid(), "sessionId": session, "status": status}), encoding="utf-8")


@pytest.mark.parametrize("reply", [REPLY, {"structuredContent": {"instance": f"{IDENT}~SECRET"}},
                                   {"content": [{"type": "text", "text": REPLY}]}])
def test_the_record_has_no_content_and_no_secret(reply):
    record = hook.note("claude", {"session_id": "s1", "hook_event_name": "PostToolUse", "cwd": "D:/private",
                                  "prompt": "личное", "tool_input": {"text": "письмо"}, "tool_response": reply})
    assert record["instance"] == IDENT and set(record) == {"kind", "session", "agent", "event", "instance", "folder"}
    assert not any(word in json.dumps(record, ensure_ascii=False) for word in ("SECRET", "личное", "письмо", "private"))


def test_any_office_call_names_the_connection():
    assert hook.instance_of({"tool_input": {"instance": f"{IDENT}~SECRET"}, "tool_response": "[]"}) == IDENT
    assert hook.instance_of({"tool_response": {"instance": IDENT}}) is None  # чужой номер приходит без секрета


def test_the_session_file_decides_and_a_dead_process_closes(tmp_path, monkeypatch):
    known = state.Sessions()
    known.apply(_event("UserPromptSubmit", instance=IDENT, folder=str(tmp_path)), 0)
    assert known.states() == {IDENT: "working"}
    _session_file(tmp_path, "idle")  # прерванный ход: хука нет, файл меняется
    known.refresh(1, True)
    assert known.states() == {IDENT: "free"}
    _session_file(tmp_path, "busy")
    known.refresh(2, True)
    assert known.states() == {IDENT: "working"}
    monkeypatch.setattr(state, "process_alive", lambda *_: False)
    known.refresh(3, True)
    assert known.states() == {IDENT: "closed"}


def test_a_vanished_file_closes_only_after_a_pause(tmp_path):
    known = state.Sessions()
    known.apply(_event("Stop", instance=IDENT, folder=str(tmp_path)), 0)
    known.refresh(1, True)
    assert known.states() == {IDENT: "free"}  # клиент без такого файла живёт по хукам
    _session_file(tmp_path, "busy")
    known.refresh(2, True)
    (tmp_path / "sessions" / "1.json").unlink()
    known.refresh(3, True)
    assert known.states() == {IDENT: "working"}
    known.refresh(3 + state.MISSING_S + 1, True)
    assert known.states() == {IDENT: "closed"}


def test_a_subagent_ends_apart_from_its_session(tmp_path):
    other = "li_ffffffffffffffff"
    known = state.Sessions()
    known.apply(_event("PostToolUse", instance=IDENT, folder=str(tmp_path)), 0)
    known.apply(_event("PostToolUse", agent="a1", instance=other, folder=str(tmp_path)), 0)
    _session_file(tmp_path, "busy")
    known.apply(_event("SubagentStop", agent="a1", folder=str(tmp_path)), 1)
    known.refresh(1, True)
    assert known.states() == {IDENT: "working", other: "closed"}


def test_codex_has_no_process_of_its_own():
    known = state.Sessions()
    known.apply(_event("Stop", kind="codex", instance=IDENT), 0)
    known.refresh(1, True)
    assert known.has("codex") and known.states() == {IDENT: "free"}
    known.refresh(2, False)
    assert known.states() == {IDENT: "closed"} and not known.has("codex")


def test_process_alive_knows_a_reused_number():
    import time

    assert state.process_alive(os.getpid(), time.time())
    if os.name == "nt":
        assert not state.process_alive(os.getpid(), 0)


def test_changes_go_at_once_and_repeats_by_the_beat(tmp_path, monkeypatch):
    clock, sent, works = [1000.0], [], [True]
    monkeypatch.setattr(watch.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(watch, "send", lambda states: sent.append(dict(states)) or works[0])
    monkeypatch.setattr(watch, "codex_running", lambda: True)
    watcher = watch.Watcher(tmp_path)

    def step(seconds, *events):
        clock[0] += seconds
        for event in events:
            hook.save(tmp_path, event)
        alive = watcher.tick()
        found, sent[:] = list(sent), []
        return found, alive

    assert step(0, _event("PostToolUse", kind="codex", instance=IDENT)) == ([{IDENT: "working"}], True)
    assert step(1) == ([], True)
    assert step(1, _event("Stop", kind="codex")) == ([{IDENT: "free"}], True)
    assert step(28) == ([{IDENT: "free"}], True)
    works[0] = False
    assert step(1, _event("SessionEnd", kind="codex"))[0] == [{IDENT: "closed"}]
    works[0] = True
    assert step(1)[0] == [] and step(5)[0] == [{IDENT: "closed"}]  # после сбоя повтор через паузу
    assert step(60) == ([], True)
    assert step(600) == ([], False)
    assert not list((tmp_path / "events").iterdir())
    assert watch.Watcher(tmp_path).sessions.states() == {IDENT: "closed"}


def test_the_key_comes_from_the_client_settings(tmp_path):
    assert watch.access(tmp_path) is None
    (tmp_path / ".vera").mkdir()
    (tmp_path / ".vera" / "room.env").write_text("ROOM_MCP_TOKEN=one\n", encoding="utf-8")
    assert watch.access(tmp_path) == (watch.DEFAULT_URL, "Bearer one")
    (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"vera-room": {
        "url": "https://x.test/mcp/", "headers": {"Authorization": "Bearer two"}}}}), encoding="utf-8")
    assert watch.access(tmp_path) == ("https://x.test/mcp", "Bearer two")


def test_install_keeps_foreign_settings_and_repeats_cleanly(tmp_path, monkeypatch):
    codex = tmp_path / "codex"
    codex.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(codex))
    monkeypatch.setattr(install, "unquoted", lambda path: path)
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    mine = {"theme": "dark", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo mine"}]}]}}
    settings.write_text(json.dumps(mine), encoding="utf-8")
    install.main([])
    first = settings.read_text(encoding="utf-8")
    after = json.loads(first)
    assert after["theme"] == "dark" and after["hooks"]["Stop"][0] == mine["hooks"]["Stop"][0]
    assert set(after["hooks"]) == set(install.CLAUDE) and after["hooks"]["PostToolUse"][0]["matcher"] == install.OFFICE_TOOLS
    assert all(one["async"] for group in after["hooks"].values() for one in group[-1]["hooks"])
    assert '"' not in json.loads((codex / "hooks.json").read_text(encoding="utf-8"))["hooks"]["Stop"][0]["hooks"][0]["command"]
    install.main([])
    assert settings.read_text(encoding="utf-8") == first
    assert json.loads(settings.with_name("settings.json.before-vera").read_text(encoding="utf-8")) == mine
    assert all((tmp_path / ".vera" / "presence" / name).is_file() for name in install.FILES)
    install.main(["--uninstall"])
    assert json.loads(settings.read_text(encoding="utf-8")) == mine
    assert json.loads((codex / "hooks.json").read_text(encoding="utf-8")) == {}
