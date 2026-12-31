"""Настройки разработчика из Студии действуют поверх .env и доходят до запуска."""
from __future__ import annotations

import pytest
from office_broker_fake import FakeBroker
from office_e4_synthetic import SyntheticAccess
from vera_shared.db import studio_items
from vera_shared.office.executors import broker_model, broker_runner, developer_settings
from vera_shared.office.executors.broker_config import configured_workers
from vera_shared.office.executors.broker_prompt import (
    ExecutorRules,
    task_prompt,
)
from vera_shared.office.executors.broker_repo import OfferedTask
from vera_shared.office.executors.developer_settings import (
    KIND,
    DeveloperSettings,
    SettingsChanged,
    current_workers,
    save_developer,
)

pytestmark = pytest.mark.asyncio
CODEX, CLAUDE = "broker-codex", "broker-claude"
CATALOG = ("codex-sub/gpt-6.2-astra", "codex-sub/gpt-6.1-sol", "codex-sub/gpt-6.2-terra", "claude-sub/claude-opus-5-6")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS",
                       f"{CODEX}=codex:gpt-6.1-sol@owner/3,{CLAUDE}=claude:claude-sonnet-5-5@claude-2")


async def test_env_applies_until_the_studio_saves_and_only_to_that_developer(sqlite_db):
    assert await current_workers() == configured_workers()
    saved = await save_developer(CODEX, DeveloperSettings("gpt-6.2-astra", ("gpt-6.2-astra", "gpt-6.1-sol"), 9), 0)
    codex, claude = await current_workers()
    assert saved.version == 1 and (codex.model, codex.max_parallel, codex.account_id) == ("gpt-6.2-astra", 9, "owner")
    assert codex.may_run("gpt-6.1-sol") and not codex.may_run("gpt-6.2-terra")
    assert claude == configured_workers()[1]


async def test_a_stale_save_is_refused(sqlite_db):
    await save_developer(CODEX, DeveloperSettings("a", None, 2), 0)
    with pytest.raises(SettingsChanged):
        await save_developer(CODEX, DeveloperSettings("b", None, 5), 0)
    assert (await current_workers())[0].model == "a"


async def test_an_unreadable_record_leaves_env_in_force(sqlite_db):
    async with developer_settings.get_session() as s:
        await studio_items.upsert(s, KIND, CODEX, {"version": 1, "model": "x", "models": ["y"], "max_parallel": 2})
        await s.commit()
    assert await current_workers() == configured_workers()


@pytest.mark.parametrize("bad", [("", None, 1), ("a b", None, 1), ("a", ("b",), 1), ("a", None, 0), ("a", None, 17),
                                 ("a", None, 1, {"a": 0}), ("a", None, 1, {"a": 17}), ("a", None, 1, {}, 10801)])
async def test_wrong_values_are_refused(bad):
    with pytest.raises(ValueError):
        DeveloperSettings(*bad)


async def test_a_model_that_is_not_ticked_is_never_launched(sqlite_db):
    await save_developer(CODEX, DeveloperSettings("gpt-6.1-sol", ("gpt-6.1-sol",), 1), 0)
    worker = (await current_workers())[0]
    broker = FakeBroker()
    broker.catalog = CATALOG
    pick = await broker_model._usual(worker, broker, ("terra",))
    assert pick.launched == "gpt-6.1-sol" and pick.why == "terra не отмечена в настройках разработчика"
    with pytest.raises(broker_model.AstraUnavailable, match="не отмечена"):
        await broker_model._astra(worker, broker, None)


async def test_the_loop_takes_new_settings_without_cancelling_runs(sqlite_db, monkeypatch):
    runner = broker_runner.BrokerExecutors(FakeBroker, access=SyntheticAccess())
    before = (await runner.reconcile())[CODEX]
    stopped = []

    async def stop(*, cancel):
        stopped.append(cancel)

    monkeypatch.setattr(before, "stop", stop)
    claude = runner.executors[CLAUDE]
    await save_developer(CODEX, DeveloperSettings("gpt-6.2-astra", None, 8), 0)
    after = await runner.reconcile()
    assert stopped == [False] and after[CLAUDE] is claude
    assert (after[CODEX].worker.model, after[CODEX].parallel()) == ("gpt-6.2-astra", 8)


async def test_a_record_of_the_old_screen_is_read_and_limits_reach_the_worker(sqlite_db):
    old = {"version": 3, "model": "gpt-6.1-sol", "models": None, "max_parallel": 2, "projects": None,
           "effort": None, "wall_timeout_s": 5400, "idle_timeout_s": 900}
    async with developer_settings.get_session() as s:
        await studio_items.upsert(s, KIND, CODEX, old)
        await s.commit()
    worker = (await current_workers())[0]
    assert (worker.wall_timeout_s, worker.max_parallel, worker.tight_limits) == (5400, 2, {})
    limits = {"gpt-6.1-sol": 1, "gpt-6.2-astra": 2}
    await save_developer(CODEX, DeveloperSettings("gpt-6.1-sol", None, 2, limits, 5400), 3)
    assert (await current_workers())[0].tight_limits == {"gpt-6.1-sol": 1}


async def test_longer_rules_do_not_push_the_card_out():
    action = "x" * 30_000
    task = OfferedTask("", 0, "main", "t", "muai", "title", None, next_action=action)
    rules = ExecutorRules("r" * 9_000, "", 9_000)
    for prompt in (task_prompt(task), task_prompt(task, rules)):
        assert prompt.rsplit("\n\n", 1)[-1] == action
        assert prompt.count(action) == 1
