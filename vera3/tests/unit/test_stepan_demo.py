import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from dashboard import stepan_demo as demo


@pytest.fixture(autouse=True)
def studio(monkeypatch):
    monkeypatch.setattr(demo, "public_role", AsyncMock(return_value=("public", "codex-sub/demo")))
from fastapi import FastAPI


@pytest.mark.asyncio
async def test_proxy_and_session(monkeypatch):
    reply = AsyncMock(side_effect=["one", RuntimeError("hidden"), "two", "three"])
    monkeypatch.setattr(demo.stepan_public_broker, "reply", reply)
    monkeypatch.setattr(demo, "_demo", demo.Demo())
    monkeypatch.delenv("STEPAN_DEMO_INGRESS_KEY", raising=False)
    app = FastAPI()
    app.include_router(demo.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://stepan2.zapleo.com"
    ) as client:
        url = "/demo/chat"
        data = {"message": "hello", "history": ["fake"]}
        assert (await client.post(url, json=data)).status_code == 404
        monkeypatch.setenv("STEPAN_DEMO_INGRESS_KEY", "k" * 32)
        assert (await client.post(url, json=data)).status_code == 404
        client.headers["x-stepan-ingress"] = "k" * 32
        bad = await client.post(url, json=data, headers={"Origin": "https://other.invalid"})
        assert bad.status_code == 403
        assert (await client.post(url, json=[])).status_code == 400
        assert (await client.post(url, json={"message": "x" * 18000})).status_code == 413
        reply.assert_not_awaited()
        first = (await client.post(url, json=data)).json()
        assert first["reply"] == "one"
        data = {"message": "next", "session": first["session"]}
        error = await client.post(url, json=data)
        assert error.status_code == 503 and "hidden" not in error.text
        assert (await client.post(url, json=data)).json()["reply"] == "two"
        assert [x["content"] for x in reply.await_args.args[0][1:]] == ["hello", "one", "next"]
        data["session"] = "forged"
        assert (await client.post(url, json=data)).json()["session"] != "forged"
        assert len(reply.await_args.args[0]) == 2


@pytest.mark.asyncio
async def test_limits_and_expiry(monkeypatch):
    chat = demo.Demo()
    reply = AsyncMock(return_value="ok")
    monkeypatch.setattr(demo.stepan_public_broker, "reply", reply)
    for i in range(120):
        assert (await chat.answer(str(i // 20), "x", "", 0)).status_code == 200
        if i == 19:
            assert (await chat.answer("0", "x", "", 0)).status_code == 429
    assert (await chat.answer("new", "x", "", 0)).status_code == 429
    token = next(iter(chat.sessions))
    assert (await chat.answer("0", "x", token, 60)).status_code == 200
    await chat.answer("0", "x", token, 7200)
    assert len(reply.await_args.args[0]) == 2


@pytest.mark.asyncio
async def test_parallel_and_retry(monkeypatch):
    chat = demo.Demo()
    gate = asyncio.Event()

    async def wait(messages, model):
        await gate.wait()
        return "ok"

    monkeypatch.setattr(demo.stepan_public_broker, "reply", wait)
    jobs = [asyncio.create_task(chat.answer("ip", "x", "", 0)) for _ in range(8)]
    await asyncio.sleep(0)
    token = next(iter(chat.sessions))
    assert (await chat.answer("other", "x", "", 0)).status_code == 429
    jobs[-1].cancel()
    with pytest.raises(asyncio.CancelledError):
        await jobs[-1]
    assert (await chat.answer("ip", "x", token, 0)).status_code == 429
    gate.set()
    await asyncio.gather(*jobs[:-1])
    assert chat.active == 0
    assert (await chat.answer("ip", "x", token, 0)).status_code == 200
