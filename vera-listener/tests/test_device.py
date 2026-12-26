"""Only synthetic installations. No live device or network."""
import hashlib
import json
from contextlib import nullcontext
from threading import Event
from unittest.mock import Mock

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from vera_listener import device
from vera_listener.config import Config


def test_requires_local_action_and_signs_only_safe_fields(tmp_path, monkeypatch):
    stop = Event()
    monkeypatch.setattr(stop, "wait", lambda _: stop.set())
    sent = []

    def capture(req, timeout):
        assert req.full_url == device.ENDPOINT and timeout < 10
        sent.append(json.loads(req.data))
        return nullcontext()

    monkeypatch.setattr(device.urllib.request, "urlopen", capture)
    device.report(tmp_path, stop)
    assert not sent and not list(tmp_path.iterdir())
    code = device.approval_code(tmp_path)
    assert device.approval_code(tmp_path) == code != device.approval_code(tmp_path / "other")
    stop.clear()
    device.report(tmp_path, stop)
    data, = sent
    assert set(data) == {"system", "release", "client", "public", "sent", "signature"}
    public = bytes.fromhex(data["public"])
    assert hashlib.sha256(public).hexdigest()[:32] == code.replace("-", "")
    message = "vera-listener/v1|{sent}|{system}|{release}|{client}".format(**data)
    Ed25519PublicKey.from_public_bytes(public).verify(bytes.fromhex(data["signature"]), message.encode())
    assert code not in str(data)


def test_corrupted_key_never_replaced(tmp_path, monkeypatch):
    stop = Event()
    monkeypatch.setattr(stop, "wait", lambda _: stop.set())
    path = tmp_path / "device-v1.bin"
    path.write_bytes(b"broken")
    device.report(tmp_path, stop)
    assert path.read_bytes() == b"broken"


def test_empty_service_signal_before_approval(tmp_path, monkeypatch):
    stop = Event()
    monkeypatch.setattr(stop, "wait", lambda _: stop.set())
    connection = Mock()
    monkeypatch.setattr(device.http.client, "HTTPSConnection", connection)
    signed = Mock()
    monkeypatch.setattr(device.urllib.request, "urlopen", signed)
    config = Config(root=tmp_path, gateway_url="https://gateway.invalid/base", internal_secret="fixture")
    device.report(tmp_path, stop, config)
    connection.assert_called_once_with("gateway.invalid", None, timeout=8)
    args, kwargs = connection.return_value.request.call_args
    assert args == ("POST", "/base/v1/voice/status")
    assert kwargs["body"] == b""
    assert kwargs["headers"] == {"X-Internal-Secret":"fixture", "User-Agent": f"VeraListener/{device.VERSION}"}
    assert not list(tmp_path.iterdir()) and not signed.called
    connection.return_value.close.assert_called_once()
    connection.reset_mock()
    for cfg in (Config(root=tmp_path), Config(root=tmp_path, gateway_url="http://example.org", internal_secret="fixture")):
        stop.clear()
        device.report(tmp_path, stop, cfg)
    assert not connection.called
    device.approval_code(tmp_path)
    stop.clear()
    signed.return_value = nullcontext()
    device.report(tmp_path, stop, config)
    assert signed.call_count == 1 and not connection.called


def test_command_is_signed_over_its_exact_bytes(tmp_path, monkeypatch):
    from vera_listener import gateway_http
    from vera_listener.command_outbox import gateway_post

    sent = []

    class Reply(nullcontext):
        status = 200

        def __enter__(self):
            return self

        def read(self):
            return b"{}"

    def capture(req, timeout):
        sent.append(req)
        return Reply()

    monkeypatch.setattr(gateway_http.urllib.request, "urlopen", capture)
    post = gateway_post("https://gateway.invalid", "fixture", tmp_path)
    assert post({"command_id": "vc-1", "instruction": "проверь отчёт"})[0]
    assert sent[0].get_header("X-listener-device") is None     # установка без ключа — как раньше
    code = device.approval_code(tmp_path)
    assert post({"command_id": "vc-1", "instruction": "проверь отчёт"})[0]
    public, stamp, signature = sent[1].get_header("X-listener-device").split(".")
    assert hashlib.sha256(bytes.fromhex(public)).hexdigest()[:32] == code.replace("-", "")
    message = f"vera-listener-command/v1|{stamp}|{hashlib.sha256(sent[1].data).hexdigest()}"
    Ed25519PublicKey.from_public_bytes(bytes.fromhex(public)).verify(
        bytes.fromhex(signature), message.encode())


def test_broken_key_does_not_stop_delivery(tmp_path):
    (tmp_path / "device-v1.bin").write_bytes(b"broken")
    assert device.command_proof(tmp_path, b"{}") == {}
