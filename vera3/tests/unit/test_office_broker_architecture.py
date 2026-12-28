"""Architecture on a Codex executor must never fall back to the slot's Sol."""
from __future__ import annotations

import pytest
from office_broker_fake import FakeBroker
from office_e4_synthetic import router, set_policy
from test_office_broker_executor import env  # noqa: F401
from test_office_broker_model import CATALOG, CODEX, chosen  # noqa: F401
from test_office_broker_recovery import _crash, _edit, _reopen, _task
from test_office_broker_resume import OTHER, _other
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.dispatch import live

pytestmark = pytest.mark.asyncio
ASTRA = "gpt-6.2-astra"


async def _start(db, broker: FakeBroker, monkeypatch, *, field: str | None = "title") -> RoomTaskRow:
    import test_office_broker_executor as kit

    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{OTHER}:primary")
    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS", CODEX)
    ex = await _other(broker)
    await set_policy(db, [OTHER])
    await kit.open_task(db, "t1")
    fields = {"title": "Очередь"}
    if field:
        fields[field] = "Единый пул ресурсов"
    await _edit(db, **fields)
    assert await live.offer_due(router(), "main", "t1") == 1
    await ex.tick()
    return await _task(db)


@pytest.mark.parametrize("models", [None, ("opus", "astra")])
async def test_architecture_uses_catalog_with_or_without_brief(sqlite_db, env, chosen, monkeypatch, models) -> None:  # noqa: F811
    if models:
        chosen(*models)
    broker = FakeBroker()
    broker.catalog = (*CATALOG, "claude-sub/gpt-9-astra")
    card = await _start(sqlite_db, broker, monkeypatch)
    assert [r.model for r in broker.submitted] == [ASTRA]
    assert card.lease_holder == OTHER
    if models is None:
        assert "PM" not in card.last_progress_text


@pytest.mark.parametrize(("catalog", "blocked"), [
    (None, False), (("claude-sub/gpt-9-astra",), False), (CATALOG, True)])
async def test_no_downgrade_when_catalog_or_submit_fails(sqlite_db, env, monkeypatch, catalog, blocked) -> None:  # noqa: F811
    broker = FakeBroker()
    broker.catalog = catalog
    if blocked:
        broker.forbidden_models = {ASTRA}
    card = await _start(sqlite_db, broker, monkeypatch, field="note")
    assert not broker.submitted and card.lease_holder is None and card.status == "open"
    assert "архитектур" in card.note
    assert ("not_allowed" if blocked else "Astra") in card.note


async def test_conflicting_pm_policy_returns_card(sqlite_db, env, chosen, monkeypatch) -> None:  # noqa: F811
    chosen("sonnet", "sol")
    broker = FakeBroker()
    broker.catalog = CATALOG
    card = await _start(sqlite_db, broker, monkeypatch, field="next_action")
    assert not broker.submitted and card.status == "open" and "выбор PM" in card.note


@pytest.mark.parametrize("models", [("astra", "opus"), ("opus",), ("sol", "sonnet"), None])
async def test_only_explicit_complex_class_requires_astra_on_other_cards(
        sqlite_db, env, chosen, monkeypatch, models) -> None:  # noqa: F811
    if models:
        chosen(*models)
    broker = FakeBroker()
    broker.catalog = CATALOG
    broker.forbidden_models = {ASTRA}
    card = await _start(sqlite_db, broker, monkeypatch, field=None)
    if models and "opus" in models:
        assert not broker.submitted and card.status == "open"
        assert "архитектур" not in card.note
    else:
        assert [r.model for r in broker.submitted] == ["gpt-6.1-sol"]


async def test_same_key_is_recovered_after_catalog_loss(sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    broker = FakeBroker()
    broker.catalog, broker.lose_answer = CATALOG, True
    await _start(sqlite_db, broker, monkeypatch)
    await _crash(sqlite_db)
    await _reopen(sqlite_db)
    broker.catalog, broker.lose_answer = None, False
    ex = await _other(broker)
    assert await live.offer_due(router(), "main", "t1") == 1
    await ex.tick()
    assert ex.runs[("main", "t1")].run_id == 101
    assert [r.model for r in broker.submitted] == [ASTRA]
