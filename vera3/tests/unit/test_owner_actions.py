"""D2: журнал действий владельца и сверка уведомлений безопасности."""
from datetime import timedelta

import pytest
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.inbox import owner_actions as oa
from vera_shared.inbox import repo as inbox_repo
from vera_shared.inbox.contracts import InboxCandidate
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
KEY = {"system": "bybit", "account": "main", "action": "api_settings_changed", "params": {"key_suffix": "ab12"}}


async def _alert(ref: str, ago: int = 0) -> int:
    at = utc_naive_now() - timedelta(minutes=ago)
    return await inbox_repo.admit(InboxCandidate("event", ref, 1, source="gmail", received_at=at))


async def _item(db, item_id: int) -> InboxItemRow:
    async with db() as s:
        return await s.get(InboxItemRow, item_id)


async def test_recorded_action_closes_alert_as_expected(sqlite_db):
    made = await oa.record(**KEY, source="duet", recorded_by="duet")
    item = await _alert("a1")
    res = await oa.reconcile(item, **KEY)
    row = await _item(sqlite_db, item)
    assert (res.reaction, res.owner_action_id) == ("expected", made.id)
    assert (row.reaction, row.status, row.owner_action_id, row.decided_by) == (
        "expected", "decided", made.id, oa.RULE)
    assert row.kind == "security" and row.decision_ms is not None


async def test_without_record_alert_goes_to_owner(sqlite_db):
    item = await _alert("a2")
    res = await oa.reconcile(item, **KEY)
    row = await _item(sqlite_db, item)
    assert (res.reaction, res.owner_action_id) == ("security_alert", None)
    assert (row.reaction, row.status) == ("security_alert", "decided")
    assert "нет действия" in row.reason


@pytest.mark.parametrize("change", [
    {"account": "other"}, {"system": "okx"}, {"action": "login_new_device"}, {"params": {"key_suffix": "zz"}},
])
async def test_match_is_exact(sqlite_db, change):
    await oa.record(**KEY, source="dot")
    item = await _alert("a3")
    assert (await oa.reconcile(item, **{**KEY, **change})).reaction == "security_alert"


async def test_window_is_30_minutes(sqlite_db):
    await oa.record(**KEY, source="dot", at=utc_naive_now() - timedelta(minutes=31))
    assert (await oa.reconcile(await _alert("a4"), **KEY)).reaction == "security_alert"
    await oa.record(**KEY, source="dot", at=utc_naive_now() - timedelta(minutes=29))
    assert (await oa.reconcile(await _alert("a5"), **KEY)).reaction == "expected"


async def test_case_and_unconfirmed(sqlite_db):
    await oa.record(**KEY, source="dot", confirmed=False)
    assert (await oa.reconcile(await _alert("a6"), **KEY)).reaction == "security_alert"
    await oa.record(**{**KEY, "system": " Bybit ", "account": "MAIN"}, source="dot")
    assert (await oa.reconcile(await _alert("a7"), **KEY)).reaction == "expected"


async def test_retro_expected_creates_action(sqlite_db):
    item = await _alert("a8", ago=5)
    await oa.reconcile(item, **KEY)
    made = await oa.mark_expected(item, **KEY, recorded_by="owner")
    row = await _item(sqlite_db, item)
    assert made.source == oa.RETRO_SOURCE and made.at == row.received_at
    assert (row.reaction, row.owner_action_id, row.decided_by) == ("expected", made.id, "owner:owner")
    assert [a.id for a in await oa.recent()] == [made.id]


async def test_unknown_item_raises(sqlite_db):
    with pytest.raises(LookupError):
        await oa.reconcile(999, **KEY)


# Четыре границы приёмки DOT (#13190).

async def test_expected_only_for_security_alert(sqlite_db):
    plain = await inbox_repo.admit(InboxCandidate("event", "plain", 1, source="telegram"))
    with pytest.raises(oa.NotSecurityAlert):
        await oa.mark_expected(plain, **KEY, recorded_by="owner")
    row = await _item(sqlite_db, plain)
    assert (row.reaction, row.status, row.owner_action_id) == (None, "new", None)
    assert await oa.recent() == []


async def test_expected_not_for_already_expected_by_rule(sqlite_db):
    await oa.record(**KEY, source="duet")
    item = await _alert("b1")
    await oa.reconcile(item, **KEY)
    with pytest.raises(oa.NotSecurityAlert):
        await oa.mark_expected(item, **KEY, recorded_by="owner")
    assert len(await oa.recent()) == 1


async def test_repeat_click_is_idempotent_and_keeps_later_decision(sqlite_db):
    item = await _alert("b2")
    await oa.reconcile(item, **KEY)
    first = await oa.mark_expected(item, **KEY, recorded_by="owner")
    again = await oa.mark_expected(item, **KEY, recorded_by="owner")
    assert again.id == first.id and len(await oa.recent()) == 1
    # Повторная сверка не перетирает решение владельца.
    res = await oa.reconcile(item, **{**KEY, "action": "login_new_device"})
    row = await _item(sqlite_db, item)
    assert (res.reaction, row.reaction, row.owner_action_id) == ("expected", "expected", first.id)


async def test_later_decision_not_overwritten(sqlite_db):
    item = await _alert("b3")
    await oa.reconcile(item, **KEY)
    async with sqlite_db() as s:
        row = await s.get(InboxItemRow, item)
        row.reaction, row.status, row.decided_by = "no_action", "closed", "owner:other"
        await s.commit()
    with pytest.raises(oa.NotSecurityAlert):
        await oa.mark_expected(item, **KEY, recorded_by="owner")
    assert (await _item(sqlite_db, item)).reaction == "no_action"
    assert await oa.recent() == []


@pytest.mark.parametrize("params", [
    {"api_secret": "x"}, {"token": "x"}, {"key_suffix": "x" * 65}, {"key_suffix": ["a"]},
    {"key_suffix": {"a": 1}}, {f"k{n}": "1" for n in range(9)},
])
async def test_params_allowlist_and_limit(sqlite_db, params):
    with pytest.raises(ValueError):
        await oa.record(**{**KEY, "params": params}, source="duet")
    item = await _alert("b4")
    await oa.reconcile(item, **KEY)
    with pytest.raises(ValueError):
        await oa.mark_expected(item, **{**KEY, "params": params}, recorded_by="owner")
    assert await oa.recent() == []
    # Непригодные параметры письма не совпадают с журналом, а показываются владельцу.
    await oa.record(**KEY, source="duet")
    assert (await oa.reconcile(await _alert("b5"), **{**KEY, "params": params})).show_owner


async def test_mismatch_reaches_owner_feed_match_does_not_alert(sqlite_db):
    await oa.record(**KEY, source="duet")
    ok = await _alert("c1")
    bad = await _alert("c2")
    assert not (await oa.reconcile(ok, **KEY)).show_owner
    assert (await oa.reconcile(bad, **{**KEY, "account": "other"})).show_owner
    items, _ = await inbox_repo.changes(None)
    shown = {i.source_ref: (i.kind, i.reaction, i.status) for i in items}
    assert shown["c2"] == ("security", "security_alert", "decided")
    assert shown["c1"][1] == "expected"
    assert [i.source_ref for i in await inbox_repo.recent() if i.reaction == "security_alert"] == ["c2"]


@pytest.mark.parametrize("params", [
    {"key_label": "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7"},  # цельный секрет
    {"key_suffix": "ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"},
    {"key_suffix": "ab"}, {"key_suffix": "ab 12"}, {"ip": "not-an-ip"}, {"ip": "999.1.1.1"},
    {"device": "free text with spaces"},
])
async def test_value_formats_reject_secret_like_values(sqlite_db, params):
    with pytest.raises(ValueError):
        await oa.record(**{**KEY, "params": params}, source="duet")
    assert await oa.recent() == []


async def test_valid_values_are_stored_and_returned(sqlite_db):
    made = await oa.record(**{**KEY, "params": {"ip": "203.0.113.7", "key_suffix": "ab12"}}, source="dot")
    assert (await oa.recent())[0].params == made.params == {"ip": "203.0.113.7", "key_suffix": "ab12"}


@pytest.mark.parametrize("change", [
    {"system": "evil"}, {"action": "free text"}, {"account": "a b"}, {"account": ""},
])
async def test_identity_is_a_closed_set(sqlite_db, change):
    with pytest.raises(ValueError):
        await oa.record(**{**KEY, **change}, source="duet")
