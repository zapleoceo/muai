"""Общее для тестов разделов Брокера в пульте: настоящая проверка ключа и адреса, ответы из памяти."""
from __future__ import annotations

import secrets
from collections.abc import Callable

import httpx
import pytest
from dashboard.console import broker_api


def upstream(monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]) -> str:
    """Брокер в памяти за общим клиентом `broker_api`. Возвращает ключ управления."""
    key = secrets.token_hex(32)
    monkeypatch.setenv("BROKER_MANAGEMENT_KEY", key)
    monkeypatch.setenv("BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.setenv("BROKER_PROJECT_KEY", "separate")
    monkeypatch.setattr(broker_api, "_transport", httpx.MockTransport(handler))
    monkeypatch.setattr(broker_api, "_held", None)
    return key
