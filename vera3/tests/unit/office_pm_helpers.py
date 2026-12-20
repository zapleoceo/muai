"""Deterministic PM subscription for local Room integration tests."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from dashboard.console import office_pm


def subscription(monkeypatch):
    monkeypatch.setattr(office_pm, "_policy", AsyncMock(return_value=SimpleNamespace(
        allowed=True, prompt="Проект и агент", receipt={"version": 1})))
    broker = AsyncMock(return_value=(json.dumps({k: "Проверить пульт на телефоне" for k in office_pm.FIELDS}), {}))
    monkeypatch.setattr(office_pm, "chat_async_via_broker", broker)
    return broker
