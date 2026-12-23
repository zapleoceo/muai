"""Клиент исполнителя Офиса: регистрация, пробы, resume, отказы без нового экземпляра,
файл состояния, разрешённый адрес и безопасные коды ошибок (room #8825)."""
from __future__ import annotations

import hashlib
import json
import sys
import urllib.error
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import office_executor_client as oec  # noqa: E402
from executor_state import StateBusy, StateFile  # noqa: E402
from room_mcp_client import ToolError  # noqa: E402

STALE = "Error executing tool office_wait: stale_instance: instance handle is stale"
HELLO = "Error executing tool office_wait: hello_required: call office_hello first"
DISABLED = "Error executing tool office_wait: tools_disabled: not enabled for this token"


class Server:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.issued = 0
        self.fail: dict[str, list[Exception]] = {}

    def __call__(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, arguments))
        queued = self.fail.get(name)
        if queued:
            raise queued.pop(0)
        if name in {"room_instance_hello", "room_executor_register"}:
            self.issued += 1
            return {"instance": f"li_{self.issued}~s", "rules": {"text": "rules", "version": 7,
                    "sha256": hashlib.sha256(b"rules").hexdigest()}}
        if name == "room_rules_ack":
            return {"ok": True, "version": arguments["version"]}
        if name == "office_hello":
            return {"status": "enrolling"}
        if name == "office_wait":
            return {"probes": [{"probe_id": "pr_1", "challenge": "c-1"}], "status": "enrolling",
                    "ready_until": None}
        if name == "office_probe_result":
            return {"passed": arguments["answer"] == "c-1", "status": "ready",
                    "current_status": "ready", "current_ready_until": "2026-12-13T01:00:00+00:00"}
        return {"status": arguments.get("status")}


@pytest.fixture
def state(tmp_path):
    with StateFile(tmp_path / "office_executor.json") as held:
        yield held


def _client(server: Server, state: StateFile) -> oec.Client:
    return oec.Client(server, projects=["Vera"], machine="acer", max_parallel=2, state=state)


def _names(server: Server) -> list[str]:
    return [name for name, _ in server.calls]


@pytest.mark.parametrize("account", [None, "", " ", "x" * 65, "foo@example.invalid", "a\nb"])
def test_cli_checks_account_before_credentials(monkeypatch, state, account):
    monkeypatch.setattr(oec, "load_env", lambda: None)
    monkeypatch.setattr(oec, "require", lambda *_: pytest.fail("read credentials"))
    if account is None:
        monkeypatch.delenv("OFFICE_EXECUTOR_ACCOUNT", raising=False)
    else:
        monkeypatch.setenv("OFFICE_EXECUTOR_ACCOUNT", account)
    with pytest.raises(ToolError, match="invalid executor account"):
        oec._client(oec.argparse.Namespace(), state)


def test_account_is_repeated_on_hello_required(monkeypatch, state):
    server = Server()
    monkeypatch.setattr(oec, "load_env", lambda: None)
    monkeypatch.setenv("OFFICE_EXECUTOR_ACCOUNT", "claude")
    monkeypatch.delenv("VERA_MCP_URL", raising=False)
    monkeypatch.setattr(oec, "require", lambda *_: "fixture")
    monkeypatch.setattr(oec, "call_tool", lambda u, t, n, a, **kw: server(n, a))
    args = oec.argparse.Namespace(projects="Vera", machine="test", max_parallel=1,
                                 runtime=oec.RUNTIME, session=None, model=None,
                                 effort=None, provider=None, workspace_id=None)
    monkeypatch.setenv("OFFICE_PROVIDER_ACCOUNT", "old-shell@example.invalid")
    client = oec._client(args, state)
    server.fail["office_wait"] = [ToolError(HELLO)]
    client.beat()
    claims = [args for name, args in server.calls if name == "office_hello"]
    assert len(claims) == 2
    assert all(c["account"] == "claude" and c["registration_version"] == 2 for c in claims)
    assert all("model" not in claim and "provider_account" not in claim for claim in claims)
    assert "office_access_probe" not in _names(server)


def test_beat_enrolls_and_echoes_the_probe(state) -> None:
    server = Server()
    result = _client(server, state).beat()
    assert _names(server) == ["room_instance_hello", "office_hello", "office_wait",
                              "office_probe_result"]
    hello = server.calls[1][1]
    assert (hello["instance"], hello["projects_available"], hello["max_parallel"]) == (
        "li_1~s", ["Vera"], 2)
    assert server.calls[3][1]["answer"] == "c-1"
    assert (result["status"], result["ready_until"]) == ("ready", "2026-12-13T01:00:00+00:00")


def test_unverified_workspace_does_not_handle_offers(monkeypatch, state) -> None:
    server = Server()

    def call(name, args):
        result = server(name, args)
        if name == "office_wait":
            result["offers"] = [{"offer_id": "off-1", "offer_epoch": 1}]
        if name == "office_access_probe":
            raise ToolError("Error executing tool office_access_probe: access_rejected:out_of_scope")
        return result

    offers = oec.OfferHandler(call)
    monkeypatch.setattr(offers, "handle", lambda *_: pytest.fail("offer handled without workspace proof"))
    client = oec.Client(
        call, projects=["Vera"], machine="acer", max_parallel=1, state=state, offers=offers,
        runtime="codex-cli", session="Acer_Vera", account="dot", workspace_id="ws-acer",
        passport={"model": {"declared": "codex-test-3"},
                  "provider_account": {"label": "fixture@example.invalid"}},
    )
    assert client.beat()["workspace_access"] == "access_rejected:out_of_scope"
    assert _names(server)[-1] == "office_access_probe"
    assert server.calls[0][1]["session"] == server.calls[2][1]["session"] == "Acer_Vera"


@pytest.mark.parametrize("label", ["fixture@example.invalid", None])
def test_cli_registers_v3_with_its_private_account_label(monkeypatch, tmp_path, capsys, label) -> None:
    server = Server()
    server.fail["office_access_probe"] = [ToolError(DISABLED)]
    monkeypatch.setattr(oec, "load_env", lambda: None)
    monkeypatch.setenv("OFFICE_EXECUTOR_ACCOUNT", "dot")
    if label:
        monkeypatch.setenv("OFFICE_PROVIDER_ACCOUNT", label)
    else:
        monkeypatch.delenv("OFFICE_PROVIDER_ACCOUNT", raising=False)
    monkeypatch.delenv("VERA_MCP_URL", raising=False)
    monkeypatch.setattr(oec, "require", lambda *_: "fixture")
    monkeypatch.setattr(oec, "call_tool", lambda u, t, n, a, **kw: server(n, a))
    state_path = tmp_path / "acer-vera.json"
    assert oec.main([
        "once", "--projects", "Vera", "--runtime", "codex-cli", "--machine", "ACERDZ",
        "--session", "Acer_Vera", "--model", "codex-test-3", "--effort", "high",
        "--provider", "openai", "--workspace-id", "ws-acer", "--state-file", str(state_path),
    ]) == 0
    issued, ack, hello = server.calls[:3]
    assert ack[0] == "room_rules_ack"
    assert issued[0] == "room_executor_register"
    assert hello[1]["registration_version"] == 3
    assert hello[1].get("provider_account") == ({"provider": "openai", "label": label} if label else None)
    assert hello[1]["model"] == {"declared": "codex-test-3", "effort": "high"}
    assert state_path.is_file()
    out = capsys.readouterr().out
    assert "workspace_access=tools_disabled" in out and (not label or label not in out)


def test_saved_handle_is_resumed_and_only_an_explicitly_stale_one_replaced(state) -> None:
    _client(Server(), state).enroll()
    resumed = Server()
    _client(resumed, state).enroll()
    assert resumed.calls[0][1]["resume"] == "li_1~s"
    stale = Server()
    stale.fail["room_instance_hello"] = [ToolError(STALE)]
    _client(stale, state).enroll()
    assert [a.get("resume") for n, a in stale.calls if n == "room_instance_hello"] == [
        "li_1~s", None]
    refused = Server()
    refused.fail["room_instance_hello"] = [ToolError("rate limited")]
    with pytest.raises(ToolError):
        _client(refused, state).enroll()
    assert _names(refused) == ["room_instance_hello"]


def test_only_a_stale_handle_during_wait_creates_a_new_instance(state) -> None:
    server = Server()
    client = _client(server, state)
    client.enroll()
    server.fail["office_wait"] = [ToolError(STALE)]
    client.beat()
    assert _names(server).count("room_instance_hello") == 2
    server.fail["office_wait"] = [ToolError(HELLO)]
    client.beat()
    assert _names(server).count("room_instance_hello") == 2
    server.fail["office_wait"] = [ToolError(DISABLED)]
    with pytest.raises(ToolError):
        client.beat()
    assert _names(server).count("room_instance_hello") == 2


def test_transport_errors_skip_a_beat_without_re_enrolling(state, capsys) -> None:
    server = Server()
    client = _client(server, state)
    client.enroll()
    server.fail["office_wait"] = [urllib.error.URLError("down")]
    oec.run(client, 5, sleep=lambda _s: None, beats=2)
    assert _names(server).count("room_instance_hello") == 1
    assert "skip: transport_error" in capsys.readouterr().err
    assert server.calls[-1] == ("office_state", {"instance": "li_1~s", "status": "offline"})


def test_state_is_private_atomic_and_tolerates_garbage(tmp_path) -> None:
    path = tmp_path / "office_executor.json"
    with StateFile(path) as held:
        assert held.load() is None
        path.write_text("{not json", encoding="utf-8")
        assert held.load() is None
        path.write_text(json.dumps({"instance": 7}), encoding="utf-8")
        assert held.load() is None
        path.write_text(json.dumps(["li_1~s"]), encoding="utf-8")
        assert held.load() is None
        held.save("li_2~s")
        assert held.load() == "li_2~s"
        assert [p.name for p in tmp_path.iterdir() if p.suffix == ".tmp"] == []
        if sys.platform != "win32":
            assert path.stat().st_mode & 0o777 == 0o600


def test_a_second_process_on_the_same_state_is_refused(tmp_path) -> None:
    path = tmp_path / "office_executor.json"
    with StateFile(path), pytest.raises(StateBusy), StateFile(path):
        pass
    with StateFile(path):
        pass


@pytest.mark.parametrize("url", ["http://dima.veranda.my/mcp", "https://evil.example/mcp",
                                 "https://dima.veranda.my.evil.example/mcp"])
def test_token_goes_only_to_the_allowed_https_origin(url) -> None:
    with pytest.raises(SystemExit):
        oec.checked_url(url)
    assert oec.checked_url("https://dima.veranda.my/mcp") == "https://dima.veranda.my/mcp"


def test_redirects_are_refused() -> None:
    handler = oec._NoRedirect()
    req = urllib.request.Request("https://dima.veranda.my/mcp")
    with pytest.raises(urllib.error.HTTPError):
        handler.redirect_request(req, None, 307, "moved", {}, "https://evil.example/mcp")


def test_errors_surface_only_as_safe_codes(tmp_path, monkeypatch, capsys) -> None:
    def refuse(*_a, **_k):
        raise ToolError(DISABLED + "; secret detail")

    monkeypatch.setenv("ROOM_MCP_TOKEN", "t" * 40)
    monkeypatch.setenv("OFFICE_EXECUTOR_ACCOUNT", "claude")
    monkeypatch.delenv("VERA_MCP_URL", raising=False)
    monkeypatch.setattr(oec, "call_tool", refuse)
    monkeypatch.setattr(oec, "STATE_FILE", tmp_path / "s.json")
    assert oec.main(["once", "--projects", "Vera"]) == 2
    err = capsys.readouterr().err
    assert "tools_disabled" in err and "secret detail" not in err
    assert oec.error_code(ToolError("anything else")) == "tool_refused"
    assert oec.error_code(StateBusy()) == "already_running"


def test_a_real_second_process_is_refused_while_the_first_holds_the_state(tmp_path) -> None:
    """Отдельный процесс ОС (на Windows — msvcrt, на POSIX — flock), не второй дескриптор."""
    import subprocess

    scripts = Path(__file__).resolve().parents[2] / "scripts"
    probe = ("import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path; "
             "from executor_state import StateBusy, StateFile\n"
             "try:\n    StateFile(Path(sys.argv[2])).__enter__()\n"
             "except StateBusy:\n    sys.exit(3)\n")
    path = tmp_path / "office_executor.json"
    with StateFile(path):
        busy = subprocess.run([sys.executable, "-c", probe, str(scripts), str(path)],
                              check=False, timeout=30)
    assert busy.returncode == 3
    free = subprocess.run([sys.executable, "-c", probe, str(scripts), str(path)],
                          check=False, timeout=30)
    assert free.returncode == 0
