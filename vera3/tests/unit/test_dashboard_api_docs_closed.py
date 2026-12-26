"""Описание API Пульта не публикуется без входа, а схема в коде строится как раньше."""
from __future__ import annotations

import httpx
import pytest
from dashboard.app import app
from dashboard.console.pult_operations import OPERATIONS


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
async def test_api_description_is_not_public(path):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="https://testserver") as client:
        response = await client.get(path)
    assert response.status_code == 404


def test_schema_is_still_built_in_code():
    assert app.openapi()["paths"]
    assert OPERATIONS
