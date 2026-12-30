"""Isolated process protocol keeps credentials off command lines and public errors."""

from __future__ import annotations

import asyncio
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from test_instagram import connected, provider  # noqa: F401
from vera_shared.instagram import client, service, store, worker


@pytest.mark.asyncio
async def test_runtime_uses_private_stdin_and_discards_provider_stderr(monkeypatch):
    process = AsyncMock()
    process.returncode = 0
    process.communicate.return_value = (b'{"state":"connected","linked":true}', None)
    start = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    result = await service.run("login", {"password": "private-password"})
    assert result["linked"]
    assert "private-password" not in str(start.call_args)
    assert start.call_args.kwargs["stderr"] == asyncio.subprocess.DEVNULL
    assert (
        json.loads(process.communicate.call_args.args[0])["args"]["password"]
        == "private-password"
    )


@pytest.mark.asyncio
async def test_failed_runtime_does_not_expose_output(monkeypatch):
    process = AsyncMock()
    process.returncode = 1
    process.communicate.return_value = (b"private-session", None)
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=process)
    )
    with pytest.raises(RuntimeError, match="^Instagram runtime unavailable$"):
        await service.run("posts")


def test_worker_returns_only_result_even_if_provider_prints(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO('{"action":"status","args":{}}'))

    def run(action, args):
        print("private-session")
        return {"state": "new"}

    monkeypatch.setattr(worker, "_run", run)
    worker.main()
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"state": "new"}
    assert "private-session" not in captured.out


def test_worker_sanitizes_provider_failures(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO('{"action":"login","args":{}}'))

    def fail(action, args):
        raise ValueError("private-password")

    monkeypatch.setattr(worker, "_run", fail)
    worker.main()
    output = capsys.readouterr().out
    assert "private-" not in output
    assert json.loads(output)["state"] == "error"

def test_factory_restores_device_and_never_automatically_resolves_challenge(
    monkeypatch,
):
    import sys

    fake = Mock()
    monkeypatch.setitem(sys.modules, "instagrapi", SimpleNamespace(Client=lambda: fake))
    settings = {"uuids": {"uuid": "device"}}
    assert client.build(settings) is fake
    fake.set_settings.assert_called_once_with(settings)
    assert fake.delay_range == [2, 5]
    assert fake.logger.disabled
    with pytest.raises(client.OwnerChallenge):
        fake.challenge_resolve({"challenge": "private-session"})
    with pytest.raises(client.OwnerChallenge):
        fake.challenge_code_handler("owner", None)


@pytest.mark.asyncio
async def test_two_factor_resumes_same_device_but_switching_account_does_not(request):
    fake = request.getfixturevalue("provider")
    two_factor = type("TwoFactorRequired", (Exception,), {})
    fake.login.side_effect = [two_factor("private-password"), True, True]
    credentials = {"username": "owner", "password": "private-password"}
    assert (await service.run("login", credentials))["state"] == "two_factor"
    assert (await service.run("login", {**credentials, "code": "123456"}))["linked"]
    assert client.build.call_args.args[0]["authorization_data"]["ds_user_id"] == "42"
    assert fake.login.call_args.kwargs["verification_code"] == "123456"
    await service.run("login", {**credentials, "username": "another"})
    assert client.build.call_args.args[0] is None
    assert "123456" not in json.dumps(store.load())


@pytest.mark.asyncio
async def test_concurrent_operations_share_a_serialized_session(request):
    fake = request.getfixturevalue("provider")
    import threading
    import time

    await connected()
    active = maximum = 0
    gate = threading.Lock()

    def posts(uid, amount):
        nonlocal active, maximum
        with gate:
            active += 1
            maximum = max(maximum, active)
        time.sleep(0.02)
        with gate:
            active -= 1
        return []

    fake.user_medias_v1.side_effect = posts
    await asyncio.gather(service.run("posts"), service.run("posts"))
    assert maximum == 1
    assert store.load()["state"] == "connected"


@pytest.mark.asyncio
async def test_disconnect_can_reset_unreadable_local_session(request):
    request.getfixturevalue("provider")
    (store.ROOT / "session").write_text("damaged-session")
    assert (await service.run("disconnect"))["state"] == "new"
    assert store.load() == {"state": "new"}


@pytest.mark.asyncio
async def test_publish_accepts_empty_caption_without_extra_confirmation(monkeypatch):
    from vera_hub.instagram_mcp import InstagramConnector

    call = AsyncMock(return_value={"pk": "1"})
    monkeypatch.setattr(service, "run", call)
    args = {"image_base64": "eA==", "caption": ""}
    result = await InstagramConnector().call_tool("publish_photo", args, {})
    assert not result["isError"]
    call.assert_awaited_once_with("publish_photo", args)
