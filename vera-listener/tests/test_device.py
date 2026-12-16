"""Only synthetic installations. No live device or network."""
import hashlib
import json
from contextlib import nullcontext
from threading import Event

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from vera_listener import device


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
