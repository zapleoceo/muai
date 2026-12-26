"""Тестовый клиент Пульта называет причину отказа сервера."""
from __future__ import annotations

import pytest
from console_kit import client
from fastapi import FastAPI, HTTPException

pytestmark = pytest.mark.asyncio


async def test_a_server_failure_is_printed_and_a_good_answer_is_not(capsys):
    app = FastAPI()

    @app.get("/down")
    async def down():
        raise HTTPException(503, "проверка входа недоступна")

    @app.get("/fine")
    async def fine():
        return {"items": []}

    async with client(app, signed_in=False) as c:
        assert (await c.get("/fine")).json() == {"items": []}
        assert capsys.readouterr().out == ""
        assert (await c.get("/down")).json() == {"detail": "проверка входа недоступна"}
    assert capsys.readouterr().out.startswith("GET /down: 503 ")
