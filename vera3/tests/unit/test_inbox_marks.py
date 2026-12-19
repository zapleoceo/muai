import importlib.util

import pytest
from dashboard.console.inbox import marks


def test_waits_for_owner_only_for_open_owner_reactions():
    assert marks.waits_for_owner({"reaction": "needs_owner", "status": "decided"})
    assert marks.waits_for_owner({"reaction": "security_alert", "status": "new"})
    assert not marks.waits_for_owner({"reaction": "needs_owner", "status": "closed"})
    assert not marks.waits_for_owner({"reaction": "spam", "status": "decided"})
    assert not marks.waits_for_owner(None)


def test_reactions_match_contract():
    from vera_shared.inbox.contracts import REACTIONS
    assert marks.REACTIONS == REACTIONS


def test_can_expect_needs_ready_open_security_alert():
    alert = {"reaction": "security_alert", "status": "decided"}
    assert marks.can_expect(alert, True)
    assert not marks.can_expect(alert, False)
    assert not marks.can_expect({**alert, "status": "closed"}, True)
    assert not marks.can_expect({"reaction": "spam", "status": "decided"}, True)
    assert not marks.can_expect(None, True)


@pytest.mark.asyncio
async def test_expected_unavailable_when_d2_module_is_absent(sqlite_db, monkeypatch):
    """Без модуля D2 (откат #293) способность определяется на лету: кнопки нет, даже если таблица существует."""
    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec",
                        lambda name, *a, **k: None if name == "vera_shared.inbox.owner_actions" else real(name, *a, **k))
    monkeypatch.setattr(marks, "_ready", (0.0, False))
    assert await marks.expected_ready() is False
    assert marks.can_expect({"reaction": "security_alert", "status": "decided"}, await marks.expected_ready()) is False
