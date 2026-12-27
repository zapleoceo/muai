"""Тестовый клиент Пульта называет код отказа и не печатает тело ответа: журнал CI открыт."""
from __future__ import annotations

import pytest
from console_kit import client
from fastapi import FastAPI
from fastapi.responses import JSONResponse, PlainTextResponse

pytestmark = pytest.mark.asyncio
SECRET = "".join(('syntheti', 'c-secret', '-1234567', '890'))


@pytest.mark.parametrize("status", [401, 403, 404, 500, 503])
@pytest.mark.parametrize(("body", "told"), [
    ({"detail": SECRET}, "unknown"),
    ({"detail": SECRET, "error_code": "session_check"}, "session_check"),
    ({"error_code": SECRET}, "unknown"),
    ({"error_code": {"token": SECRET}}, "unknown"),
    ([SECRET], "unknown"),
])
async def test_a_refusal_is_told_by_its_code_only(capsys, status, body, told):
    app = FastAPI()
    app.add_api_route("/refused", lambda: JSONResponse(body, status))
    async with client(app, signed_in=False) as c:
        assert (await c.get("/refused", params={"key": SECRET})).json() == body
    assert capsys.readouterr().out == f"GET /refused: {status} {told}\n"


async def test_plain_text_is_not_printed_and_a_good_answer_is_silent(capsys):
    app = FastAPI()
    app.add_api_route("/down", lambda: PlainTextResponse(SECRET, 502))
    app.add_api_route("/fine", lambda: {"items": []})
    async with client(app, signed_in=False) as c:
        assert (await c.get("/fine")).json() == {"items": []}
        assert capsys.readouterr().out == ""
        assert (await c.get("/down")).text == SECRET
    assert capsys.readouterr().out == "GET /down: 502 unknown\n"
