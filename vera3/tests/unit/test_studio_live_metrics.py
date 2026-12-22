"""An unavailable metric must not be silently treated as a zero."""
from unittest.mock import AsyncMock

import pytest
from dashboard.console import studio_broker
from fastapi import HTTPException

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(("reader", "body"), [
    (studio_broker.pool, {"providers": [{"total": 3}]}),
    (studio_broker.pool, {"providers": [{"alive": None, "dead": 0, "cooldown": 0, "total": 0}]}),
    (studio_broker.jobs, {"jobs": None}),
    (studio_broker.jobs, {"jobs": [{"labels": {"source": "vera-studio"}}]}),
])
async def test_invalid_data(monkeypatch, reader, body):
    monkeypatch.setattr(studio_broker, "request", AsyncMock(return_value=body))
    with pytest.raises(HTTPException) as caught:
        await reader()
    assert caught.value.status_code == 502


async def test_zero_is_real_data(monkeypatch):
    zero = {"alive": 0, "dead": 0, "cooldown": 0, "total": 0}
    monkeypatch.setattr(studio_broker, "request", AsyncMock(return_value={"providers": [zero]}))
    assert await studio_broker.pool() == zero
