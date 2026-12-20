"""Deterministic PM subscription for local Room integration tests."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from dashboard.console import office_pm


def subscription(monkeypatch, *, registered=True):
    if registered:
        async def routes(db, now, project, goal, models, **kwargs):
            active, _ = await office_pm.selection.presence(now)
            names = ("Acer_Panel", "Acer_Vera", "Acer_Office", "DOT")
            return {name: office_pm.selection._Route("dot", "claude-sonnet-5-5") for name in names
                    if name.casefold() in active or name == "Acer_Office" and project != "Vera"}
        monkeypatch.setattr(office_pm.selection, "pm_routes", routes)
    monkeypatch.setattr(office_pm, "_policy", AsyncMock(return_value=SimpleNamespace(
        allowed=True, prompt="Проект и агент", receipt={"version": 1})))
    broker = AsyncMock(return_value=(json.dumps({
        **{k: "Проверить пульт на телефоне" for k in office_pm.FIELDS},
        "complexity": "standard", "model": "sonnet", "qa_required": True,
        "decision_reason": "Обычная доработка"}), {}))
    monkeypatch.setattr(office_pm, "chat_async_via_broker", broker)
    return broker
