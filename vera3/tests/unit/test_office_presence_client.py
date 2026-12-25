"""Хуки присутствия на компьютере: что уходит, когда и как они ставятся."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import office_presence as hook
import office_presence_install as install
import office_presence_state as state
import office_presence_watch as watch

HANDLE = "li_0123456789abcdef~SECRET_-1"
IDENT = "li_0123456789abcdef~" + hashlib.sha256(b"SECRET_-1").hexdigest()
REPLY = json.dumps({"instance": HANDLE, "rules": "текст правил"})


def _event(name: str, session: str = "s1", **more) -> dict:
    return {"kind": "claude", "session": session, "agent": None, "event": name, "instance": None, "folder": None, **more}


def _session_file(folder: Path, status: str, session: str = "s1", pid: int | None = None) -> None:
    (folder / "sessions").mkdir(parents=True, exist_ok=True)
    (folder / "sessions" / "1.json").write_text(json.dumps(
        {"pid": pid or os.getpid(), "sessionId": session, "status": status}), encoding="utf-8")


@pytest.mark.parametrize("reply", [REPLY, {"structuredContent": {"instance": HANDLE}},
                                   {"content": [{"type": "text", "text": REPLY}]}])
def test_the_record_has_no_content_and_no_secret(reply):
    record = hook.note("claude", {"session_id": "s1", "hook_event_name": "PostToolUse", "cwd": "D:/private",
                                  "prompt": "личное", "tool_input": {"text": "письмо"}, "tool_response": reply})
    assert record["instance"] == IDENT and set(record) == {
        "kind", "session", "agent", "event", "instance", "turn", "journal", "folder", "pid"}
    assert not any(word in json.dumps(record, ensure_ascii=False) for word in ("SECRET", "личное", "письмо", "private"))


def test_any_office_call_names_the_connection():
    assert hook.instance_of({"tool_input": {"instance": HANDLE}, "tool_response": "[]"}) == IDENT
    assert hook.instance_of({"tool_response": {"instance": IDENT.partition("~")[0]}}) is None  # чужой номер приходит без секрета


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


@pytest.mark.parametrize("kind", ["claude", "codex"])
def test_without_a_session_file_the_client_process_decides(kind, monkeypatch):
    known, alive = state.Sessions(), [True]
    monkeypatch.setattr(state, "process_alive", lambda pid, _since: pid == 7 and alive[0])
    known.apply(_event("UserPromptSubmit", kind=kind, instance=IDENT, pid=7), 0)
    known.refresh(3600, True)
    assert known.states() == {IDENT: "working"}  # долгий ход без событий
    alive[0] = False
    known.refresh(3601, True)
    assert known.states() == {IDENT: "closed"}


@pytest.mark.parametrize("kind", ["claude", "codex"])
def test_a_session_nobody_sees_is_trusted_for_ninety_seconds(kind):
    known = state.Sessions()
    known.apply(_event("UserPromptSubmit", kind=kind, instance=IDENT), 0)
    known.refresh(90, True)
    assert known.states() == {IDENT: "working"}
    known.refresh(91, True)
    assert known.states() == {IDENT: "closed"}


def test_the_client_is_found_behind_a_shell(monkeypatch):
    monkeypatch.setattr(hook.os, "getppid", lambda: 3)
    monkeypatch.setattr(hook, "_processes", lambda: {3: (2, "pwsh.exe"), 2: (1, "Codex.exe"), 1: (0, "explorer.exe")})
    assert hook.program() == 2
    monkeypatch.setattr(hook, "_processes", lambda: {3: (1, "pwsh.exe"), 1: (0, "explorer.exe")})
    assert hook.program() is None


def test_the_process_table_is_real():
    known = hook._processes()
    assert known[os.getpid()][0] == os.getppid()


@pytest.mark.parametrize("error", [http.client.BadStatusLine("мусор"), http.client.IncompleteRead(b""), OSError()])
def test_a_broken_answer_does_not_stop_the_watcher(monkeypatch, error):
    def fail(*_, **__):
        raise error

    monkeypatch.setattr(watch, "access", lambda *_: ("https://x.test/mcp", "Bearer one"))
    monkeypatch.setattr(watch.OPENER, "open", fail)
    assert watch.send(("claude", None), {IDENT: "free"}) is False


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_a_redirect_gets_no_key_and_does_not_stop_the_watcher(tmp_path, monkeypatch, code):
    seen = []

    class Server(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append((self.server.server_port, self.headers["Authorization"]))
            self.rfile.read(int(self.headers["Content-Length"] or 0))
            self.send_response(code)
            self.send_header("Location", f"http://127.0.0.1:{other.server_port}/mcp/presence")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST

        def log_message(self, *_):
            pass

    with HTTPServer(("127.0.0.1", 0), Server) as own, HTTPServer(("127.0.0.1", 0), Server) as other:
        for server in (own, other):
            threading.Thread(target=server.serve_forever, daemon=True).start()
        monkeypatch.setattr(watch, "access", lambda *_: (f"http://127.0.0.1:{own.server_port}/mcp", "Bearer one"))
        monkeypatch.setattr(watch, "codex_running", lambda: True)
        watcher = watch.Watcher(tmp_path)
        hook.save(tmp_path, _event("Stop", kind="codex", instance=IDENT))
        assert watcher.tick() and watcher.failed_at and not watcher.sent
        for server in (own, other):
            server.shutdown()
    assert seen == [(own.server_port, "Bearer one")]


def test_the_key_goes_only_over_https(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    settings = {"url": "http://x.test/mcp", "headers": {"Authorization": "Bearer one"}}
    (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"vera-room": settings}}), encoding="utf-8")
    assert watch.access("claude", tmp_path / ".claude") is None


def test_codex_has_no_process_of_its_own():
    known = state.Sessions()
    known.apply(_event("Stop", kind="codex", instance=IDENT), 0)
    known.refresh(1, True)
    assert known.has("codex") and known.states() == {IDENT: "free"}
    known.refresh(2, False)
    assert known.states() == {IDENT: "closed"} and not known.has("codex")


def _line(kind: str, turn: str, **more) -> str:
    return json.dumps({"timestamp": "2026-12-25T00:00:00Z", "ordinal": 1, "type": "event_msg",
                       "payload": {"type": kind, "turn_id": turn, **more}}, separators=(",", ":")) + "\n"


@pytest.mark.parametrize("end", ["task_complete", "turn_aborted"])
def test_the_codex_journal_ends_a_turn_without_its_hook(tmp_path, end):
    known, journal = state.Sessions(), tmp_path / "rollout.jsonl"

    def shown(now, *lines):
        with journal.open("a", encoding="utf-8") as file:
            file.writelines(lines)
        known.refresh(now, True)
        return known.states()[IDENT]

    def begins(now, turn):
        known.apply(_event("UserPromptSubmit", kind="codex", instance=IDENT, turn=turn, journal=str(journal),
                           pid=os.getpid()), now)

    start = time.time()
    begins(start, "t1")
    known.refresh(start, True)
    assert known.states() == {IDENT: "working"}  # новый разговор: журнала ещё нет
    quoted = _line("agent_message", "t1", message='"task_complete"')
    assert shown(start + 1, _line("task_started", "t1"), quoted) == "working"
    assert shown(start + 2, _line(end, "t1")[:40]) == "working"  # строка ещё пишется
    assert shown(start + 3, _line(end, "t1", last_agent_message="личное")[40:]) == "free"
    begins(start + 4, "t2")
    assert shown(start + 4) == "working"  # прошлый конец хода новый не гасит
    assert shown(start + 5, _line("task_started", "t2"), "x" * 50 + "\n") == "working"
    assert "личное" not in json.dumps(known.items, ensure_ascii=False)
    journal.unlink()
    known.refresh(start + 6, True)
    assert known.states() == {IDENT: "working"}
    known.refresh(start + 6 + state.MISSING_S + 1, True)
    assert known.states() == {IDENT: "closed"}


def test_only_the_tail_of_a_big_journal_is_read(tmp_path, monkeypatch):
    journal = tmp_path / "rollout.jsonl"
    journal.write_text(_line("task_complete", "t0") + "y" * 500 + "\n" + _line("task_started", "t1"), encoding="utf-8")
    monkeypatch.setattr(state, "TAIL_B", 300)
    size = journal.stat().st_size
    assert state.turn_mark(journal, -1) == (size, "working", "t1")
    assert state.turn_mark(journal, size) == (size, None, None)


def test_the_codex_hook_brings_its_journal_and_turn():
    event = {"session_id": "s1", "hook_event_name": "Stop", "transcript_path": "D:/x.jsonl", "turn_id": "t1"}
    assert {key: hook.note("codex", event)[key] for key in ("journal", "turn")} == {"journal": "D:/x.jsonl", "turn": "t1"}
    assert hook.note("claude", event)["journal"] is None


def test_process_alive_knows_a_reused_number():
    assert state.process_alive(os.getpid(), time.time())
    if os.name == "nt":
        assert not state.process_alive(os.getpid(), 0)


def test_changes_go_at_once_and_repeats_by_the_beat(tmp_path, monkeypatch):
    clock, sent, works = [1000.0], [], [True]
    monkeypatch.setattr(watch.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(watch, "send", lambda _client, states: sent.append(dict(states)) or works[0])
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


CLAUDE_KEY = {"mcpServers": {"vera-room": {"url": "https://x.test/mcp/", "headers": {"Authorization": "Bearer claude"}}}}


def _codex_config(folder: Path, line: str) -> None:
    folder.mkdir(exist_ok=True)
    (folder / "config.toml").write_text(
        f'[mcp_servers.vera-room]\nurl = "https://x.test/mcp"\n{line}\n', encoding="utf-8")


def test_each_program_uses_its_own_key(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("CODEX_ROOM_KEY", "codex")
    monkeypatch.setenv("CODEX_ROOM_HEADER", "Bearer codex")
    claude, codex, own = tmp_path / ".claude", tmp_path / ".codex", tmp_path / "own"
    assert watch.access("claude", str(claude)) is watch.access("codex", str(codex)) is None
    (tmp_path / ".claude.json").write_text(json.dumps(CLAUDE_KEY), encoding="utf-8")
    assert watch.access("claude", str(claude)) == ("https://x.test/mcp", "Bearer claude")
    assert watch.access("codex", str(codex)) is watch.access("claude", str(own)) is None  # чужой ключ не берётся
    own.mkdir()
    (own / ".claude.json").write_text(json.dumps(CLAUDE_KEY), encoding="utf-8")
    assert watch.access("claude", str(own)) == ("https://x.test/mcp", "Bearer claude")
    for line in ('bearer_token_env_var = "CODEX_ROOM_KEY"', 'http_headers = { Authorization = "Bearer codex" }',
                 'env_http_headers = { Authorization = "CODEX_ROOM_HEADER" }'):
        _codex_config(codex, line)
        assert watch.access("codex", str(codex)) == ("https://x.test/mcp", "Bearer codex")
    for line in ('bearer_token_env_var = "NOT_SET_ANYWHERE"', "", "broken"):
        _codex_config(codex, line)
        assert watch.access("codex", str(codex)) is None


def test_states_go_apart_and_a_program_without_a_key_stays_silent(tmp_path, monkeypatch):
    other, sent = "li_ffffffffffffffff~" + "f" * 64, []

    class Answer:
        __enter__ = __exit__ = lambda *_: None

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(watch, "codex_running", lambda: True)
    monkeypatch.setattr(watch.OPENER, "open", lambda request, timeout: sent.append(
        (request.get_header("Authorization"), json.loads(request.data)["sessions"])) or Answer())
    (tmp_path / ".claude.json").write_text(json.dumps(CLAUDE_KEY), encoding="utf-8")
    watcher, codex = watch.Watcher(tmp_path / "presence"), tmp_path / ".codex"
    hook.save(watcher.home, _event("Stop", instance=IDENT, folder=str(tmp_path / ".claude")))
    watcher.tick()
    hook.save(watcher.home, _event("Stop", "s2", kind="codex", instance=other, folder=str(codex)))
    watcher.tick()
    assert sent == [("Bearer claude", {IDENT: "free"})]
    _codex_config(codex, 'http_headers = { Authorization = "Bearer codex" }')
    watcher.failed_at.clear()
    watcher.tick()
    assert sent[1:] == [("Bearer codex", {other: "free"})]


def test_the_installer_says_which_program_has_no_key(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / ".claude.json").write_text(json.dumps(CLAUDE_KEY), encoding="utf-8")
    install.warn_without_key("claude", tmp_path / ".claude")
    assert not capsys.readouterr().out
    install.warn_without_key("codex", tmp_path / ".codex")
    hint = capsys.readouterr().out
    assert "Неизвестно" in hint and "config.toml" in hint and watch.SERVER in hint and hint.count("\n") == 1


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
    folder, started = tmp_path / ".vera" / "presence", []
    monkeypatch.setattr(install, "start_watcher", lambda *args: started.append(args[0]))

    def run_watcher():
        ready = threading.Event()

        def work():
            with watch.only_one(folder):
                ready.set()
                watcher = watch.Watcher(folder)
                while watcher.tick():
                    time.sleep(0.05)

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        assert ready.wait(5)
        return thread

    old = run_watcher()
    install.main([])
    old.join(5)
    assert not old.is_alive() and started == [folder]  # обновление перезапускает наблюдателя
    last = run_watcher()
    install.main(["--uninstall"])
    last.join(5)
    assert not last.is_alive() and not folder.exists() and started == [folder]
    assert json.loads(settings.read_text(encoding="utf-8")) == mine
    assert json.loads((codex / "hooks.json").read_text(encoding="utf-8")) == {}
