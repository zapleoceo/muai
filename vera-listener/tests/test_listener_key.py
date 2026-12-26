"""Свой ключ слушателя вместо общего секрета (VOI-11). Без сети и живых устройств."""
from __future__ import annotations

import email.utils
import io
import time
import urllib.error
from contextlib import nullcontext
from threading import Event
from unittest.mock import Mock

import pytest

import vera_listener.config as config_mod
import vera_listener.gateway_http as gw
from vera_listener import __main__ as entry
from vera_listener import device, tray
from vera_listener.command_outbox import gateway_post
from vera_listener.config import Config
from vera_listener.outbox import Outbox
from vera_listener.sender import Sender
from vera_listener.status import Status

KEY = "listener-key-fixture"
SECRET = "internal-secret-fixture"


def _load(tmp_path, monkeypatch, text: str) -> Config:
    env = tmp_path / "listener.env"
    env.write_text(text, encoding="utf-8")
    monkeypatch.setattr(config_mod, "ENV_FILE", env)
    monkeypatch.setattr(config_mod, "LEGACY_ENV_FILE", tmp_path / "none.env")
    for name in ("INTERNAL_SECRET", "VERA_LISTENER_TOKEN", "VERA_LISTENER_AUDIO_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    return config_mod.load_config()


class _Reply:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return b'{"ok": true, "event_id": 1}'


def _capture(monkeypatch) -> list:
    seen: list = []

    def urlopen(request, timeout):
        seen.append(request)
        return _Reply()

    monkeypatch.setattr(gw.urllib.request, "urlopen", urlopen)
    return seen


class TestConfig:
    def test_key_replaces_the_secret_everywhere(self, tmp_path, monkeypatch):
        config = _load(tmp_path, monkeypatch, f"INTERNAL_SECRET={SECRET}\nVERA_LISTENER_TOKEN= {KEY} \n")
        assert config.gateway_auth == {"Authorization": f"Bearer {KEY}"}
        assert config.audio_token == KEY

    def test_without_the_key_the_old_secret_is_used(self, tmp_path, monkeypatch):
        config = _load(tmp_path, monkeypatch, f"INTERNAL_SECRET={SECRET}\n")
        assert config.gateway_auth == {"X-Internal-Secret": SECRET}
        assert config.listener_token == "" and config.audio_token == ""

    def test_the_key_wins_over_the_old_audio_token(self, tmp_path, monkeypatch):
        config = _load(tmp_path, monkeypatch,
                       f"VERA_LISTENER_TOKEN={KEY}\nVERA_LISTENER_AUDIO_TOKEN=clip\n")
        assert config.audio_token == KEY

    def test_old_audio_token_alone_still_serves_the_clip(self, tmp_path, monkeypatch):
        config = _load(tmp_path, monkeypatch,
                       f"INTERNAL_SECRET={SECRET}\nVERA_LISTENER_AUDIO_TOKEN=clip\n")
        assert config.audio_token == "clip" and config.gateway_auth == {"X-Internal-Secret": SECRET}

    def test_template_moves_the_secret_before_deleting_it(self, tmp_path, monkeypatch):
        """Секрет из listener.env берёт claude_chat_sync: удалить раньше переноса — 401."""
        text = entry.TEMPLATE
        assert 0 < text.index("vera_sync.env") < text.index("удаляй")
        assert _load(tmp_path, monkeypatch, text).gateway_auth == {}

    def test_nothing_configured_means_no_access(self):
        assert Config().gateway_auth == {}

    def test_keys_never_show_in_repr(self):
        text = repr(Config(internal_secret=SECRET, listener_token=KEY, audio_token="clip-value"))
        assert SECRET not in text and KEY not in text and "clip-value" not in text


class TestSending:
    def test_session_goes_with_the_key_and_without_the_secret(self, tmp_path, monkeypatch):
        seen = _capture(monkeypatch)
        sender = Sender(Config(root=tmp_path, internal_secret=SECRET, listener_token=KEY),
                        Outbox(tmp_path / "queue"))
        assert sender.post({"utterances": []})[0]
        [request] = seen
        assert request.get_header("Authorization") == f"Bearer {KEY}"
        assert request.get_header("X-internal-secret") is None

    def test_session_without_the_key_goes_as_before(self, tmp_path, monkeypatch):
        seen = _capture(monkeypatch)
        Sender(Config(root=tmp_path, internal_secret=SECRET), Outbox(tmp_path / "queue")).post({})
        assert seen[0].get_header("X-internal-secret") == SECRET
        assert seen[0].get_header("Authorization") is None

    def test_command_goes_with_the_key(self, tmp_path, monkeypatch):
        seen = _capture(monkeypatch)
        post = gateway_post("https://gw.invalid", Config(listener_token=KEY).gateway_auth, tmp_path)
        assert post({"command_id": "vc-1", "instruction": "проверь"})[0]
        assert seen[0].get_header("Authorization") == f"Bearer {KEY}"
        assert seen[0].get_header("X-internal-secret") is None

    @pytest.mark.parametrize("code", [401, 403])
    def test_a_refused_key_keeps_the_session_in_the_queue(self, monkeypatch, code):
        """Ключ на ноутбуке задали раньше сервера — сессия ждёт, а не уезжает в failed/."""
        def refuse(request, timeout):
            raise urllib.error.HTTPError(request.full_url, code, "refused", {},
                                         io.BytesIO(b'{"detail":"invalid voice listener token"}'))

        monkeypatch.setattr(gw.urllib.request, "urlopen", refuse)
        ok, retryable, info = gw.post_json("https://gw.invalid/v1/voice/session",
                                            {"Authorization": f"Bearer {KEY}"}, {})
        assert not ok and retryable
        assert KEY not in info


def _once(monkeypatch) -> Event:
    stop = Event()
    monkeypatch.setattr(stop, "wait", lambda _: stop.set())
    return stop


class TestPresence:
    def test_presence_goes_with_the_key(self, tmp_path, monkeypatch):
        connection = Mock()
        monkeypatch.setattr(device.http.client, "HTTPSConnection", connection)
        config = Config(root=tmp_path, gateway_url="https://gw.invalid",
                        internal_secret=SECRET, listener_token=KEY)
        device.report(tmp_path, _once(monkeypatch), config)
        _args, kwargs = connection.return_value.request.call_args
        assert kwargs["headers"] == {"Authorization": f"Bearer {KEY}",
                                     "User-Agent": f"VeraListener/{device.VERSION}"}


class TestProblems:
    def test_unreadable_device_key_is_a_visible_reason(self, tmp_path, monkeypatch):
        (tmp_path / "device-v1.bin").write_bytes(b"broken")
        status = Status()
        device.report(tmp_path, _once(monkeypatch), status=status)
        [reason] = status.snapshot()["problems"]
        assert "ключ установки не читается" in reason and "broken" not in reason
        assert (tmp_path / "device-v1.bin").read_bytes() == b"broken"
        (tmp_path / "device-v1.bin").unlink()
        device.report(tmp_path, _once(monkeypatch), status=status)
        assert status.snapshot()["problems"] == []

    @pytest.mark.parametrize(("offset", "word"), [(300, "отстают"), (-300, "спешат")])
    def test_clock_drift_over_120_s_is_a_visible_reason(self, tmp_path, monkeypatch, offset, word):
        """`offset` — сервер относительно ноутбука."""
        connection = Mock()
        response = connection.return_value.getresponse.return_value
        response.getheader.return_value = email.utils.formatdate(time.time() + offset, usegmt=True)
        monkeypatch.setattr(device.http.client, "HTTPSConnection", connection)
        status = Status()
        config = Config(root=tmp_path, gateway_url="https://gw.invalid", listener_token=KEY)
        device.report(tmp_path, _once(monkeypatch), config, status=status)
        [reason] = status.snapshot()["problems"]
        assert word in reason and "120" in reason and KEY not in reason
        response.getheader.return_value = email.utils.formatdate(time.time() + 30, usegmt=True)
        device.report(tmp_path, _once(monkeypatch), config, status=status)
        assert status.snapshot()["problems"] == []

    def test_a_refused_signal_still_tells_the_time(self, tmp_path, monkeypatch):
        """Сервер отвергает сигнал со сбитыми часами 403 — причина видна именно тогда."""
        def refuse(request, timeout):
            headers = {"Date": email.utils.formatdate(time.time() - 500, usegmt=True)}
            raise urllib.error.HTTPError(request.full_url, 403, "refused", headers, io.BytesIO())

        monkeypatch.setattr(device.urllib.request, "urlopen", refuse)
        device.approval_code(tmp_path)
        status = Status()
        device.report(tmp_path, _once(monkeypatch), status=status)
        [reason] = status.snapshot()["problems"]
        assert "спешат" in reason

    def test_signed_signal_date_is_checked_too(self, tmp_path, monkeypatch):
        class Signal(nullcontext):
            headers = {"Date": email.utils.formatdate(time.time() - 500, usegmt=True)}

            def __enter__(self):
                return self

        monkeypatch.setattr(device.urllib.request, "urlopen", lambda req, timeout: Signal())
        device.approval_code(tmp_path)
        status = Status()
        device.report(tmp_path, _once(monkeypatch), status=status)
        [reason] = status.snapshot()["problems"]
        assert "спешат" in reason

    @pytest.mark.parametrize("header", [None, "", "не дата", "Thu, 25 Dec 2026 10:00:00"])
    def test_no_usable_date_says_nothing(self, header):
        assert device.clock_skew_s(header) is None

    def test_limit_is_the_servers_freshness_window(self):
        assert device.clock_problem(119.0) is None and device.clock_problem(-120.0) is None
        assert device.clock_problem(121.0) and device.clock_problem(-121.0)

    def test_tray_shows_the_reason(self):
        snap = {"state": "idle", "queued": 0, "sent": 0, "dropped": 0, "last_error": None,
                "uptime_s": 1.0, "since_sent_s": None, "problems": ["часы ноутбука спешат"]}
        lines = tray.tooltip(snap).split("\n")
        assert "внимание: часы ноутбука спешат" in lines
        assert lines[1].startswith("отправлено")       # строка меню трея — по-прежнему счётчики
