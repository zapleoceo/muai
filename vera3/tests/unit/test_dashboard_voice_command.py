"""Страница голосовой просьбы и её клип в пульте — только владельцу.

Вход как у `/events/{id}`: без сессии — на `/login`, клип не отдаётся ни
байтом. Владельцу — текст, фрагмент и `<audio>`; клипа нет — так и сказано.
Голос не кэшируется: `Cache-Control: private, no-store`.
"""
from __future__ import annotations

import base64
import os
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("TOKEN_SECRET", base64.urlsafe_b64encode(b"0" * 32).decode())
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "1:test")
os.environ.setdefault("OWNER_TELEGRAM_ID", "169510539")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

import pytest  # noqa: E402
from dashboard.app import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from vera_shared.voice_command_audio import StoredClip, VoiceCommandView  # noqa: E402

client = TestClient(app, follow_redirects=False)
ROUTES = "dashboard.voice_command_routes"
CLIP = b"RIFF\x24\x00\x00\x00WAVEfmt "


def _owner_cookie() -> dict[str, str]:
    from dashboard.auth import COOKIE_NAME
    from dashboard.auth_routes import _set_session_cookie
    from starlette.responses import Response
    resp = Response()
    _set_session_cookie(resp)
    header = resp.headers.get("set-cookie", "")
    return {COOKIE_NAME: header.split(";")[0].split("=", 1)[1]}


def _view(clip: StoredClip | None) -> VoiceCommandView:
    command = SimpleNamespace(
        instruction="", event_id=42, spoken_at=datetime(2026, 12, 13, 9, 30),
        confidence=0.93, source={"guard": "own", "guard_version": 2, "doubts": [],
                                 "app": "Code.exe"})
    event = SimpleNamespace(
        content_text="Голосовое поручение Вере: посмотри логи деплоя",
        metadata_={"fragment": [{"start": 5.0, "end": 9.0,
                                 "text": "Вера, мне нужна помощь, <b>логи</b>"}]})
    return VoiceCommandView(command, event, clip)


@pytest.mark.parametrize("path", ["/voice/commands/vc-1", "/voice/commands/vc-1/audio.wav"])
def test_without_owner_session_goes_to_login(path):
    with patch(f"{ROUTES}.load_command_view", AsyncMock()) as load, \
         patch(f"{ROUTES}.clip_content", AsyncMock(return_value=CLIP)) as content:
        r = client.get(path)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert CLIP not in r.content
    load.assert_not_called()
    content.assert_not_called()


def test_forged_cookie_is_not_the_owner():
    from dashboard.auth import COOKIE_NAME
    with patch(f"{ROUTES}.clip_content", AsyncMock(return_value=CLIP)):
        r = client.get("/voice/commands/vc-1/audio.wav",
                       cookies={COOKIE_NAME: "owner:169510539:9999999999.bad"})
    assert r.status_code == 303


def test_owner_gets_the_wav_privately():
    with patch(f"{ROUTES}.clip_content", AsyncMock(return_value=CLIP)):
        r = client.get("/voice/commands/vc-1/audio.wav", cookies=_owner_cookie())
    assert r.status_code == 200 and r.content == CLIP
    assert r.headers["content-type"] == "audio/wav"
    assert r.headers["cache-control"] == "private, no-store"


def test_owner_missing_clip_is_404():
    with patch(f"{ROUTES}.clip_content", AsyncMock(return_value=None)):
        r = client.get("/voice/commands/vc-1/audio.wav", cookies=_owner_cookie())
    assert r.status_code == 404


def test_page_shows_text_fragment_and_player():
    view = _view(StoredClip(size_bytes=1234, duration_ms=4200, sha256="a" * 64))
    with patch(f"{ROUTES}.load_command_view", AsyncMock(return_value=view)):
        r = client.get("/voice/commands/vc-1", cookies=_owner_cookie())
    assert r.status_code == 200
    assert "посмотри логи деплоя" in r.text
    assert "&lt;b&gt;логи&lt;/b&gt;" in r.text
    assert '<audio controls' in r.text and "/voice/commands/vc-1/audio.wav" in r.text
    assert "0.93" in r.text and 'href="/events/42"' in r.text
    assert r.headers["cache-control"] == "private, no-store"


def test_page_without_clip_says_so():
    with patch(f"{ROUTES}.load_command_view", AsyncMock(return_value=_view(None))):
        r = client.get("/voice/commands/vc-1", cookies=_owner_cookie())
    assert "клип ещё не загружен" in r.text and "<audio" not in r.text


def test_unknown_command_page_is_404():
    with patch(f"{ROUTES}.load_command_view", AsyncMock(return_value=None)):
        r = client.get("/voice/commands/vc-x", cookies=_owner_cookie())
    assert r.status_code == 404
