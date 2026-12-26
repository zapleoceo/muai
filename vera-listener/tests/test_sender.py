"""Отправщик: успех чистит очередь, сеть — держит, битое тело — в failed."""
from __future__ import annotations

import vera_listener.gateway_http as gw
import vera_listener.sender as snd
from vera_listener import command_outbox
from vera_listener.config import Config
from vera_listener.outbox import Outbox
from vera_listener.sender import Sender


def _ready(box: Outbox, name: str) -> None:
    path = box.start(name, "2026-08-25T10:00:00", app="zoom.exe",
                     window_title=None, device_hint=None)
    box.append(path, 1.0, "mic", "текст")
    box.finish(path, "2026-08-25T10:01:00")


def _sender(tmp_path, result) -> tuple[Sender, Outbox]:
    box = Outbox(tmp_path / "queue")
    sender = Sender(Config(root=tmp_path, internal_secret="s"), box)
    sender.post = lambda payload: result  # noqa: ARG005
    return sender, box


def test_successful_send_clears_the_queue(tmp_path):
    sender, box = _sender(tmp_path, (True, True, "HTTP 200"))
    _ready(box, "a")
    _ready(box, "b")
    assert sender.flush() == (2, 0)
    assert box.ready() == []


def test_network_failure_keeps_everything_for_later(tmp_path):
    sender, box = _sender(tmp_path, (False, True, "URLError"))
    _ready(box, "a")
    _ready(box, "b")
    sent, left = sender.flush()
    assert (sent, left) == (0, 2)
    assert sender.backoff_s > 0


def test_rejected_body_is_parked_not_retried_forever(tmp_path):
    sender, box = _sender(tmp_path, (False, False, "HTTP 422: bad"))
    _ready(box, "a")
    assert sender.flush() == (0, 0)
    assert (box.failed_dir / "a.jsonl").exists()


def _names(box: Outbox) -> list[str]:
    return [path.stem for path in box.ready()]


def test_one_refused_session_does_not_hold_the_others(tmp_path, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(snd.time, "monotonic", lambda: now[0])
    sender, box = _sender(tmp_path, None)
    calls = []

    def post(payload):
        calls.append(payload["meeting_id"])
        return (False, True, "HTTP 403: no") if calls[-1] == "a" else (True, True, "HTTP 200")

    sender.post = post
    for name in ("a", "b", "c"):
        _ready(box, name)
    assert sender.flush() == (2, 1)
    # Будит отправщик к сроку отказанной, а не к общей нарастающей паузе.
    assert _names(box) == ["a"] and sender.backoff_s == sender.config.send_interval_s
    _ready(box, "d")                                # новая сессия паузу отказанной не ждёт
    assert sender.flush() == (1, 1) and calls == ["a", "b", "c", "d"]
    now[0] += sender.config.send_interval_s         # срок подошёл — отказанную пробуем снова
    sender.post = lambda payload: (True, True, "HTTP 200")  # noqa: ARG005
    assert sender.flush() == (1, 0)


def test_a_refused_key_pauses_each_session_not_the_queue(tmp_path):
    """VOI-10: 401 — пауза своей сессии, как у поручений; проход идёт дальше."""
    sender, box = _sender(tmp_path, None)
    calls = []
    sender.post = lambda payload: calls.append(payload) or (False, True, "HTTP 401: key")
    _ready(box, "a")
    _ready(box, "b")
    assert sender.flush() == (0, 2)
    assert len(calls) == 2 and sender.backoff_s > 0
    assert sender.flush() == (0, 2) and len(calls) == 2    # обе ждут своих пауз


def test_everything_refused_keeps_everything(tmp_path):
    sender, box = _sender(tmp_path, (False, True, "HTTP 403: error code: 1010"))
    _ready(box, "a")
    _ready(box, "b")
    assert sender.flush() == (0, 2)
    assert _names(box) == ["a", "b"] and not list(box.failed_dir.iterdir())


def test_backoff_resets_once_the_queue_drains(tmp_path, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(snd.time, "monotonic", lambda: now[0])
    sender, box = _sender(tmp_path, (False, True, "URLError"))
    _ready(box, "a")
    sender.flush()
    assert sender.backoff_s > 0
    now[0] += sender.config.send_backoff_max_s      # пауза сессии истекла
    sender.post = lambda payload: (True, True, "HTTP 200")  # noqa: ARG005
    assert sender.flush() == (1, 0)
    assert sender.backoff_s == 0.0


def _sender_body(tmp_path, monkeypatch, body: str) -> tuple[Sender, Outbox]:
    import vera_listener.sender as snd
    monkeypatch.setattr(snd, "post_json_body",
                        lambda url, secret, payload: (True, True, "HTTP 200", body))
    box = Outbox(tmp_path / "queue")
    return Sender(Config(root=tmp_path, internal_secret="s"), box), box


def test_accepted_keeps_the_file_for_retry(tmp_path, monkeypatch):
    sender, box = _sender_body(
        tmp_path, monkeypatch,
        '{"ok": true, "event_id": null, "accepted": true, "deduped": false}')
    _ready(box, "a")
    assert sender.flush() == (0, 1)
    assert sender.backoff_s > 0


def test_deduped_and_event_are_final(tmp_path, monkeypatch):
    for body in ('{"ok": true, "event_id": null, "deduped": true}',
                 '{"ok": true, "event_id": 7, "accepted": false}'):
        sender, box = _sender_body(tmp_path, monkeypatch, body)
        _ready(box, "a")
        assert sender.flush() == (1, 0)


def test_non_json_success_is_final(tmp_path, monkeypatch):
    sender, box = _sender_body(tmp_path, monkeypatch, "OK")
    _ready(box, "a")
    assert sender.flush() == (1, 0)


class _Response:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_clip_put_carries_the_listener_token_not_the_internal_secret(monkeypatch):
    seen = []

    def urlopen(request, timeout):
        seen.append(request)
        return _Response()

    monkeypatch.setattr(gw.urllib.request, "urlopen", urlopen)
    ok, _retryable, info = gw.put_bytes("https://gw/v1/voice/command/vc-1/audio",
                                         "tok", b"RIFF", "audio/wav")
    assert ok and info == "HTTP 200"
    [request] = seen
    assert request.get_method() == "PUT"
    assert request.get_header("Authorization") == "Bearer tok"
    assert request.get_header("X-internal-secret") is None
    assert request.get_header("Content-type") == "audio/wav"


def test_gateway_upload_puts_with_the_token(monkeypatch):
    calls = []
    monkeypatch.setattr(command_outbox, "put_bytes",
                        lambda *args: calls.append(args) or (True, True, "HTTP 200"))
    command_outbox.gateway_upload("https://gw", "tok")("vc-1", b"RIFF")
    assert calls == [("https://gw/v1/voice/command/vc-1/audio", "tok", b"RIFF",
                      "audio/wav")]
