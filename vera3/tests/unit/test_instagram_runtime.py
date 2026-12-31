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
async def test_runtime_uses_private_stdin_and_discards_provider_stderr(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "ROOT", tmp_path)
    monkeypatch.setenv("HUB_SECRET_KEY", "synthetic-key-" * 4)
    monkeypatch.setenv("DATABASE_URL", "private-db")
    process = AsyncMock()
    process.returncode = 0
    private = {"settings": {"cookies": "private-session"}, "state": "connected"}
    reply = {"result": {"state": "connected", "linked": True}, "session": private}
    process.communicate.return_value = (json.dumps(reply).encode(), None)
    start = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    result = await service.run("login", {"sessionid": "private-password"})
    assert result == reply["result"]
    assert store.load() == private
    assert start.call_args.kwargs["env"] == {"PYTHONUTF8": "1"}
    assert b"synthetic-key" not in process.communicate.call_args.args[0]
    assert b"private-db" not in process.communicate.call_args.args[0]
    assert "private-password" not in str(start.call_args)
    assert start.call_args.kwargs["stderr"] == asyncio.subprocess.DEVNULL
    assert (
        json.loads(process.communicate.call_args.args[0])["args"]["sessionid"]
        == "private-password"
    )
    process.communicate.return_value = (b'{"result":{"state":"connected"},"session":null}', None)
    await service.run("status")
    assert json.loads(process.communicate.call_args.args[0])["session"] == {"state": "connected"}
    assert store.load() == private


@pytest.mark.asyncio
async def test_cancelled_operation_reaps_worker_and_releases_lock(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "ROOT", tmp_path)
    process = SimpleNamespace(returncode=None, kill=Mock(), wait=AsyncMock(),
                              communicate=AsyncMock(side_effect=asyncio.CancelledError))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    with pytest.raises(asyncio.CancelledError):
        await service.run("status")
    process.kill.assert_called_once()
    process.wait.assert_awaited_once()
    async with asyncio.timeout(1), store.locked():
        assert not (tmp_path / "session").exists()


@pytest.mark.asyncio
async def test_failed_runtime_does_not_expose_output(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "ROOT", tmp_path)
    process = AsyncMock()
    process.returncode = 1
    process.communicate.return_value = (b"private-session", None)
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=process)
    )
    with pytest.raises(RuntimeError, match="^Instagram runtime unavailable$"):
        await service.run("posts")


def test_worker_returns_only_result_even_if_provider_prints(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO('{"action":"status","args":{},"session":{}}'))

    def run(action, args, session):
        print("private-session")
        return {"state": "new"}, None

    monkeypatch.setattr(worker, "_run", run)
    worker.main()
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"result": {"state": "new"}, "session": None}
    assert "private-session" not in captured.out


def test_worker_sanitizes_provider_failures(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO('{"action":"login","args":{},"session":{}}'))

    def fail(action, args, session):
        raise ValueError("private-password")

    monkeypatch.setattr(worker, "_run", fail)
    worker.main()
    output = capsys.readouterr().out
    assert "private-" not in output
    assert json.loads(output)["result"]["state"] == "error"
    assert json.loads(output)["session"] is None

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
async def test_same_account_keeps_its_device_and_another_gets_a_new_one(request):
    fake = request.getfixturevalue("provider")
    await connected()
    await connected()
    assert client.build.call_args.args[0]["authorization_data"]["ds_user_id"] == "42"
    await service.run("login", {"sessionid": "421%3Aprivate-session-value%3A7"})
    assert client.build.call_args.args[0] is None
    assert fake.login_by_sessionid.call_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["login_by_sessionid", "user_medias_v1"])
@pytest.mark.parametrize(("error", "state"), [("LoginRequired", "refused"), ("ChallengeRequired", "challenge")])
async def test_refused_cookies_are_named_and_keep_a_working_login(request, caplog, step, error, state):
    fake = request.getfixturevalue("provider")
    broken = type(error, (Exception,), {})("private-session")
    getattr(fake, step).side_effect = broken
    result = await service.run("login", {"sessionid": "42%3Aprivate-session-value%3A7"})
    assert result["state"] == state and not result["linked"] and "reason" not in result
    assert store.load()["state"] == state
    assert error in caplog.text and "private-" not in caplog.text + json.dumps(result)
    getattr(fake, step).side_effect = None
    await connected()
    getattr(fake, step).side_effect = broken
    assert (await service.run("login", {"sessionid": "42%3Aprivate-session-value%3A7"}))["state"] == state
    assert store.load()["state"] == "connected"


@pytest.mark.asyncio
async def test_state_of_the_former_password_login_reads_as_not_connected(request):
    request.getfixturevalue("provider")
    store.save({"state": "two_factor", "settings": {}, "username": "owner"})
    assert await service.run("status") == {"state": "new", "linked": False, "hint": ""}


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
