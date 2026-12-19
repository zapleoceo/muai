"""D2: журнал действий владельца и сверка уведомлений безопасности."""
from datetime import timedelta

import pytest
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.inbox import owner_actions as oa
from vera_shared.inbox import repo as inbox_repo
from vera_shared.inbox.contracts import InboxCandidate
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
KEY = {"system": "bybit", "account": "main", "action": "api_settings_changed", "params": {"key": "ab12"}}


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
    {"account": "other"}, {"system": "okx"}, {"action": "login_new_device"}, {"params": {"key": "zz"}},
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
