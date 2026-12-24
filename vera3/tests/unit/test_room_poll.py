"""Режим poll слушателя: повторы при обрывах, выход при отказе токена, общий срок, SSE."""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import room_mcp_client as client  # noqa: E402
import room_poll as rp  # noqa: E402
import room_registration as reg

URL = "https://vera.test/mcp"


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.now += s


def _http(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(URL, code, "x", {}, io.BytesIO())  # type: ignore[arg-type]


def _script(steps: list[Any], clock: Clock, calls: list[dict[str, Any]]):
    def call(_url, _token, name, args, timeout):
        assert name == "room_inbox_wait"
        assert args["instance"] == "mine"
        assert timeout > args["timeout_s"]
        calls.append(args)
        clock.now += args["timeout_s"] if not steps else 0.5
        step = steps.pop(0) if steps else {"messages": [], "timed_out": True}
        if isinstance(step, Exception):
            raise step
        return step
    return call


def test_returns_first_batch_and_keeps_after_fixed() -> None:
    clock, calls = Clock(), []
    steps: list[Any] = [{"messages": [], "timed_out": True},
                        {"messages": [{"id": 7}], "timed_out": False}]
    code, res = rp.poll(URL, "t", 5, 600, instance="mine", rules_path=Path("unused"), call=_script(steps, clock, calls),
                        sleep=clock.sleep, clock=clock)
    assert code == rp.EXIT_OK and res["messages"] == [{"id": 7}]
    assert [c["after_id"] for c in calls] == [5, 5]
    assert clock.sleeps == []


def test_delivers_private_startup_request_without_room_messages() -> None:
    clock, calls = Clock(), []
    response = {"messages": [], "passport_request": {"tool": "room_executor_report"}}
    code, result = rp.poll(URL, "t", 5, 60, instance="mine", rules_path=Path("unused"),
                           call=_script([response], clock, calls), sleep=clock.sleep, clock=clock)
    assert code == rp.EXIT_OK and result == response
    assert len(calls) == 1 and calls[0]["after_id"] == 5


def test_listener_prints_private_request_without_moving_the_room_cursor(monkeypatch, capsys) -> None:
    import room_push_listener as listener

    response = {"messages": [], "passport_request": {"tool": "room_executor_report"}}
    monkeypatch.setenv("ROOM_EXECUTOR_SESSION", "fixture")
    monkeypatch.setattr(listener, "register_listener", lambda *args: ("mine", Path("unused")))
    monkeypatch.setattr(listener, "poll", lambda *args, **kwargs: (rp.EXIT_OK, response))
    assert listener.run_poll(URL, "t", 5, 60, None) == rp.EXIT_OK
    assert json.loads(capsys.readouterr().out) == {"passport_request": response["passport_request"]}


def test_pool_consent_is_sent_only_when_asked_and_on_every_request() -> None:
    for pool in (False, True):
        clock, calls = Clock(), []
        rp.poll(URL, "t", None, 200, instance="mine", rules_path=Path("unused"), session="s", pool=pool,
                call=_script([], clock, calls), sleep=clock.sleep, clock=clock)
        assert len(calls) == 3
        assert all(call.get("pool") is (True if pool else None) for call in calls)
        assert all(call["session"] == "s" for call in calls)


def test_network_drops_and_overload_are_retried_with_backoff() -> None:
    clock, calls = Clock(), []
    steps: list[Any] = [urllib.error.URLError("reset"), ConnectionResetError(), _http(429),
                        _http(502), TimeoutError(), {"messages": [{"id": 1}]}]
    code, _ = rp.poll(URL, "t", None, 600, instance="mine", rules_path=Path("unused"), call=_script(steps, clock, calls),
                      sleep=clock.sleep, clock=clock)
    assert code == rp.EXIT_OK
    assert clock.sleeps == [1.0, 2.0, 5.0, 10.0, 30.0]
    assert all("after_id" not in c for c in calls)


def test_backoff_resets_after_success() -> None:
    clock, calls = Clock(), []
    steps: list[Any] = [ConnectionResetError(), {"messages": []}, ConnectionResetError(),
                        {"messages": [{"id": 2}]}]
    rp.poll(URL, "t", None, 600, instance="mine", rules_path=Path("unused"), call=_script(steps, clock, calls),
            sleep=clock.sleep, clock=clock)
    assert clock.sleeps == [1.0, 1.0]


@pytest.mark.parametrize("code", [401, 403])
def test_rejected_token_exits_without_retry(code: int) -> None:
    clock, calls = Clock(), []
    result = rp.poll(URL, "t", None, 600, instance="mine", rules_path=Path("unused"), call=_script([_http(code)], clock, calls),
                     sleep=clock.sleep, clock=clock)
    assert result == (rp.EXIT_AUTH, None) and len(calls) == 1


def test_overall_timeout_caps_each_request() -> None:
    clock, calls = Clock(), []
    code, _ = rp.poll(URL, "t", None, 100, instance="mine", rules_path=Path("unused"), call=_script([], clock, calls),
                      sleep=clock.sleep, clock=clock)
    assert code == rp.EXIT_TIMEOUT
    assert [c["timeout_s"] for c in calls] == [80, 20]


def test_parse_body_accepts_json_and_sse() -> None:
    payload = {"jsonrpc": "2.0", "id": 2, "result": {"structuredContent": {"a": 1}}}
    assert client.parse_body(json.dumps(payload).encode()) == payload
    sse = f"event: message\ndata: {json.dumps(payload)}\n\n".encode()
    assert client.parse_body(sse) == payload
    with pytest.raises(ValueError):
        client.parse_body(b"event: ping\n\n")


@pytest.fixture
def fake_mcp():
    seen: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a: Any) -> None:
            return None

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append({"auth": self.headers["Authorization"], "ua": self.headers["User-Agent"],
                         "session": self.headers.get("Mcp-Session-Id"), "body": body})
            if body["method"] == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            if body["method"] == "initialize":
                out = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "x"}}
            elif body["method"] == "tools/list":
                out = {"jsonrpc": "2.0", "id": 2, "result": {"tools": [
                    {"name": "room_inbox", "inputSchema": {"properties": {"limit": {}}}},
                    {"name": "room_inbox_wait", "inputSchema": {"properties": {"pool": {}, "to": {}}}}]}}
            else:
                out = {"jsonrpc": "2.0", "id": 2, "result": {
                    "content": [{"type": "text", "text": "{}"}],
                    "structuredContent": {"messages": [{"id": 9}], "timed_out": False}}}
            data = f"event: message\ndata: {json.dumps(out)}\n\n".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Mcp-Session-Id", "s-1")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/mcp", seen
    server.shutdown()


def test_call_tool_speaks_mcp_over_sse(fake_mcp) -> None:
    url, seen = fake_mcp
    res = client.call_tool(url, "tok", "room_inbox_wait", {"timeout_s": 5}, 10)
    assert res == {"messages": [{"id": 9}], "timed_out": False}
    assert [s["body"]["method"] for s in seen] == [
        "initialize", "notifications/initialized", "tools/call"]
    assert [s["session"] for s in seen] == [None, "s-1", "s-1"]
    assert all(s["auth"] == "Bearer tok" for s in seen)
    assert all(s["ua"] == client.USER_AGENT for s in seen)


def test_tool_parameters_come_from_the_server_schema(fake_mcp) -> None:
    url, seen = fake_mcp
    assert client.tool_parameters(url, "tok", "room_inbox_wait") == {"pool", "to"}
    assert client.tool_parameters(url, "tok", "missing") == frozenset()
    assert seen[2]["body"]["method"] == "tools/list" and seen[2]["session"] == "s-1"


def test_call_tool_raises_on_tool_error(monkeypatch) -> None:
    replies = iter([("s", b"{}"), ("s", b""), ("s", json.dumps(
        {"jsonrpc": "2.0", "id": 2, "result": {"isError": True,
                                               "content": [{"text": "boom"}]}}).encode())])
    monkeypatch.setattr(client, "_rpc", lambda *_a: next(replies))
    with pytest.raises(client.ToolError, match="boom"):
        client.call_tool(URL, "t", "room_inbox_wait", {})


def test_env_file_fills_only_missing_keys(tmp_path, monkeypatch) -> None:
    import room_env

    f = tmp_path / "room.env"
    f.write_text("# c\nROOM_MCP_TOKEN='from-file'\nVERA_MCP_URL=https://x.test/mcp\nbad line\n",
                 encoding="utf-8")
    monkeypatch.delenv("ROOM_MCP_TOKEN", raising=False)
    monkeypatch.setenv("VERA_MCP_URL", "https://env.test/mcp")
    room_env.load_env(f)
    assert room_env.require("ROOM_MCP_TOKEN") == "from-file"
    assert room_env.require("VERA_MCP_URL") == "https://env.test/mcp"
    monkeypatch.delenv("ROOM_MCP_TOKEN")
    room_env.load_env(tmp_path / "missing.env")
    with pytest.raises(SystemExit, match="ROOM_MCP_TOKEN"):
        room_env.require("ROOM_MCP_TOKEN")


def _rules(version):
    text = f"Памятка {version}\n"
    return {"version": version, "text": text, "sha256": hashlib.sha256(text.encode()).hexdigest()}


def test_register_and_poll_refresh_rules_before_returning_messages(tmp_path, monkeypatch):
    monkeypatch.setenv("ROOM_EXECUTOR_SESSION", "Acer_Tests")
    monkeypatch.setenv("ROOM_EXECUTOR_MODEL", "test-model-1")
    monkeypatch.setenv("ROOM_EXECUTOR_EFFORT", "high")
    monkeypatch.setattr(reg.Path, "home", lambda: tmp_path)
    calls = []

    def wire(url, token, name, args, timeout=None):
        calls.append((name, args))
        if name == "room_executor_register":
            digest = args.pop("recovery_sha256")
            assert len(digest) == 64 and "recovery" not in args
            assert args == {"label": "Acer_Tests", "session": "Acer_Tests",
                            "model": "test-model-1", "resume": None}
            return {"ok": True, "instance": "mine~handle", "rules": _rules(7)}
        if name == "room_rules_ack":
            rules = _rules(args["version"])
            saved, = tmp_path.rglob("*.md")
            assert saved.read_bytes() == rules["text"].encode()
            if os.name != "nt":
                assert not saved.stat().st_mode & 0o077
            assert args["sha256"] == rules["sha256"]
            return {"ok": True, "version": args["version"]}
        if name == "room_executor_report":
            assert args["instance"] == "mine~handle"
            assert args["model"] == {"declared": "test-model-1", "effort": "high"}
            assert args["limits_source"] == "unknown"
            return {"ok": True, "passport_receipt": {"recorded": True, "rules_version": 7}}
        assert args["instance"] == "mine~handle" and args["session"] == "Acer_Tests"
        if len(calls) == 4:
            return {"ok": False, "required": "room_rules_ack", "rules": _rules(8)}
        return {"messages": [{"id": 12}]}

    monkeypatch.setattr(reg, "call_tool", wire)
    instance, path = reg.register_listener(URL, "t")
    code, result = rp.poll(URL, "t", 5, 15, instance=instance, rules_path=path, session="Acer_Tests", call=wire)
    assert code == 0 and result["messages"] == [{"id": 12}]
    assert [name for name, _ in calls] == ["room_executor_register", "room_rules_ack",
                                         "room_executor_report", "room_inbox_wait",
                                         "room_rules_ack", "room_inbox_wait"]
    assert calls[3] == calls[5]


@pytest.mark.parametrize("reason", ["bad_hash", "refused", "register"])
def test_unverified_rules_never_expose_messages_or_loop(tmp_path, reason):
    calls = []
    rules = _rules(8)
    if reason == "bad_hash":
        rules["text"] += "!"
    required = "room_executor_register" if reason == "register" else "room_rules_ack"

    def wire(url, token, name, args, timeout):
        calls.append(name)
        if name == "room_rules_ack":
            return {"ok": False, "rules_outdated": True}
        return {"ok": False, "required": required, "rules": rules, "messages": [{"id": 9}]}

    assert rp.poll(URL, "t", 5, 10, instance="mine", rules_path=tmp_path / "rules.md",
                   call=wire) == (rp.EXIT_AUTH, None)
    assert calls == ["room_inbox_wait"] + (["room_rules_ack"] if reason == "refused" else [])


def test_post_retry_is_bounded_and_keeps_id(tmp_path):
    calls = []

    def wire(name, args):
        calls.append((name, args))
        if name == "room_rules_ack":
            return {"ok": True, "version": 7}
        return {"ok": False, "required": "room_rules_ack", "rules": _rules(7)}

    with pytest.raises(reg.RegistrationError):
        reg.checked_call(wire, "room_post", {"instance": "s", "message_id": "one"}, tmp_path / "rules.md")
    assert len(calls) == 3 and calls[0] == calls[2]


def test_body_limit_is_sent_only_when_asked() -> None:
    for limit in (0, 1):
        clock, calls = Clock(), []
        rp.poll(URL, "t", None, 80, instance="mine", rules_path=Path("unused"), body_chars=limit,
                call=_script([], clock, calls), sleep=clock.sleep, clock=clock)
        assert [call.get("max_body_chars") for call in calls] == [limit or None]


class Registry:
    """Сервер, который навсегда связывает метку с первым handle."""

    def __init__(self) -> None:
        self.owners: dict[str, str] = {}
        self.principal: str | None = "claude"
        self.lose_reply = False
        self.issued = 0

    def __call__(self, _url, _token, name, args, timeout=None):
        if name == "room_rules_ack":
            return {"ok": True, "version": 7}
        if name == "room_executor_report":
            return {"ok": True, "passport_receipt": {"recorded": True, "rules_version": 7}}
        assert name == "room_executor_register"
        session, resume = args["session"], args.get("resume")
        if resume and self.owners.get(session) != resume:
            raise client.ToolError("stale_instance: synthetic")
        if not resume and session in self.owners:
            raise client.ToolError("registration_conflict: synthetic")
        self.issued += 1
        self.owners[session] = f"li~{self.issued}"
        if self.lose_reply:
            self.lose_reply = False
            raise TimeoutError
        return {"ok": True, "instance": self.owners[session], "principal": self.principal,
                "rules": _rules(7)}


@pytest.fixture
def registry(tmp_path, monkeypatch) -> Registry:
    monkeypatch.setenv("ROOM_EXECUTOR_SESSION", "Acer_Tests")
    monkeypatch.setenv("ROOM_EXECUTOR_MODEL", "test-model-1")
    monkeypatch.delenv("ROOM_EXECUTOR_LABEL", raising=False)
    monkeypatch.setattr(reg.Path, "home", lambda: tmp_path)
    server = Registry()
    monkeypatch.setattr(reg, "call_tool", server)
    return server


@pytest.mark.parametrize("registered_before", [False, True])
def test_lost_registration_reply_continues_under_a_new_label(registry, registered_before) -> None:
    if registered_before:
        reg.register_listener(URL, "t", recover=True)
    registry.lose_reply = True
    with pytest.raises(TimeoutError):
        reg.register_listener(URL, "t", recover=True)
    instance, _path = reg.register_listener(URL, "t", recover=True)
    label = reg.bound_session(URL, "Acer_Tests")
    assert label.startswith("Acer_Tests-") and registry.owners[label] == instance
    # Следующий запуск продолжает новую метку, а не заводит ещё одну.
    reg.register_listener(URL, "t", recover=True)
    assert reg.bound_session(URL, "Acer_Tests") == label and len(registry.owners) == 2


class KeyedRegistry(Registry):
    """Сервер с ключом самовосстановления: сохраняет sha256 ключа и по ключу возвращает тот же экземпляр."""

    def __init__(self) -> None:
        super().__init__()
        self.keys: dict[str, str] = {}
        self.recovered = 0

    def __call__(self, _url, _token, name, args, timeout=None):
        session = args.get("session")
        if name == "room_executor_register" and args.get("recovery") and not args.get("resume"):
            if self.keys.get(session) != hashlib.sha256(args["recovery"].encode()).hexdigest():
                raise client.ToolError("registration_conflict: synthetic")
            self.recovered += 1
            self.issued += 1
            self.owners[session] = f"li~{self.issued}"
            return {"ok": True, "instance": self.owners[session], "principal": self.principal,
                    "rules": _rules(7)}
        result = super().__call__(_url, _token, name, args, timeout)
        if name == "room_executor_register" and args.get("recovery_sha256"):
            self.keys.setdefault(session, args["recovery_sha256"])
        return result


@pytest.mark.parametrize("recover", [False, True])
def test_lost_handle_comes_back_under_the_same_label_with_the_key(tmp_path, monkeypatch, recover) -> None:
    monkeypatch.setenv("ROOM_EXECUTOR_SESSION", "DOT")
    monkeypatch.setenv("ROOM_EXECUTOR_MODEL", "test-model-1")
    monkeypatch.delenv("ROOM_EXECUTOR_LABEL", raising=False)
    monkeypatch.setattr(reg.Path, "home", lambda: tmp_path)
    server = KeyedRegistry()
    monkeypatch.setattr(reg, "call_tool", server)
    reg.register_listener(URL, "t", recover=recover)
    server.lose_reply = True  # The new handle never arrives: only a stale one is saved.
    with pytest.raises(TimeoutError):
        reg.register_listener(URL, "t", recover=recover)
    instance, _path = reg.register_listener(URL, "t", recover=recover)
    assert server.recovered == 1 and server.owners == {"DOT": instance}
    assert reg.bound_session(URL, "DOT") == "DOT"
    key_files = list(tmp_path.rglob("*.recovery.json"))
    assert len(key_files) == 1
    if os.name != "nt":  # Windows keeps no POSIX mode, the profile folder is private there.
        assert key_files[0].stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("recover", [False, True])
def test_listener_keeps_the_new_key_after_its_own_was_withdrawn(tmp_path, monkeypatch, recover) -> None:
    monkeypatch.setenv("ROOM_EXECUTOR_SESSION", "DOT")
    monkeypatch.setenv("ROOM_EXECUTOR_MODEL", "test-model-1")
    monkeypatch.delenv("ROOM_EXECUTOR_LABEL", raising=False)
    monkeypatch.setattr(reg.Path, "home", lambda: tmp_path)
    server = KeyedRegistry()
    fresh = "n" * 43

    def call(url, token, name, args, timeout=None):
        withdrawn = args.get("recovery_sha256") == hashlib.sha256(old.encode()).hexdigest()
        result = server(url, token, name, args, timeout)
        if name == "room_executor_register" and withdrawn:
            server.keys["DOT"] = hashlib.sha256(fresh.encode()).hexdigest()
            return {**result, "recovery_key": fresh}
        return result

    old = reg.recovery_key(URL, "DOT")
    monkeypatch.setattr(reg, "call_tool", call)
    reg.register_listener(URL, "t", recover=recover)
    assert reg.recovery_key(URL, "DOT") == fresh
    server.lose_reply = True
    with pytest.raises(TimeoutError):
        reg.register_listener(URL, "t", recover=recover)
    reg.register_listener(URL, "t", recover=recover)
    assert server.recovered == 1 and reg.bound_session(URL, "DOT") == "DOT"


def test_label_of_another_owner_is_not_replaced(registry) -> None:
    registry.owners["Acer_Tests"] = "li~foreign"
    for _ in range(2):
        with pytest.raises(client.ToolError, match="registration_conflict"):
            reg.register_listener(URL, "t", recover=True)
    assert reg.bound_session(URL, "Acer_Tests") == "Acer_Tests" and len(registry.owners) == 1


@pytest.mark.parametrize("principal", ["dot", "DOT", None])
def test_listener_refuses_the_shared_personal_principal(registry, principal) -> None:
    registry.principal = principal
    with pytest.raises(reg.RegistrationError, match="principal"):
        reg.register_listener(URL, "t", recover=True, refuse=frozenset({"dot"}))
    reg.register_listener(URL, "t", recover=True)  # открытой сессии отказ не касается


def test_installer_skips_the_store_alias() -> None:
    script = Path(__file__).resolve().parents[2] / "scripts" / "install-room-listener.ps1"
    raw = script.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    assert '-notlike "*\\Microsoft\\WindowsApps\\*"' in text and "[string]$Python" in text


@pytest.mark.parametrize("valid", [True, False])
def test_outdated_rules_never_withhold_the_answer(tmp_path, capsys, valid):
    calls = []
    rules = _rules(8) if valid else {"text": "broken"}

    def wire(name, args):
        calls.append(name)
        if name == "room_rules_ack":
            return {"ok": True, "version": args["version"]}
        return {"messages": [{"id": 9}], "rules_outdated": True, "rules": rules}

    result = reg.checked_call(wire, "room_inbox_wait", {"instance": "mine"},
                              tmp_path / "rules.md")
    assert result["messages"] == [{"id": 9}]
    assert calls == ["room_inbox_wait"] + (["room_rules_ack"] if valid else [])
    assert ("rules not acknowledged" in capsys.readouterr().err) is not valid
