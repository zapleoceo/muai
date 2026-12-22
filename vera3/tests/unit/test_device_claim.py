"""A session on the named computer, or an explicit claim of a mere mention, takes a device card."""
import pytest
from test_device_delivery import _setup
from test_device_mentions import _deliver, _intake, _next
from test_inbox_dispatch import add
from test_open_pool import _join
from test_pool_rules import _claim
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import common_pool, device_route
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.room import task_cancel, tasks
from vera_shared.room.task_errors import TaskBusy
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
BODY = "Проверь звук на Acer."


async def _passport(sqlite_db, joined, computer, principal="claude", *, behind=0):
    """The hardware of a report made `behind` registrations ago."""
    await add(sqlite_db, Reg(executor_id=joined["instance_id"], principal=principal, runtime="Room MCP",
                             machine="", status="enrolling", epoch=joined["epoch"] - behind,
                             hardware={"name": computer} if computer else None))


async def _screen(sqlite_db, joined, key):
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", key))
        return await common_pool.screen(db, row, (joined["instance_id"],), utc_naive_now())


async def _cancel(key, held):
    return await task_cancel.cancel(room="main", task_id=key, agent="claude",
                                    fencing_token=held["fencing_token"], reason="Устарела")


def test_devices_are_only_the_clear_places_of_work():
    assert device_route.devices("Проверка", BODY) == {"acer"}
    assert device_route.devices("Узнать цену на Acer") == set()


@pytest.mark.parametrize("computer", ["Acer", "acer-laptop", "Эйсер Acer Aspire"])
async def test_session_on_the_named_computer_is_given_the_card(sqlite_db, monkeypatch, computer):
    fresh = await _join(sqlite_db, "claude", "Fresh")
    await _passport(sqlite_db, fresh, computer)
    key = await _intake(sqlite_db, monkeypatch, BODY)
    assert await _screen(sqlite_db, fresh, key) == (fresh["instance_id"],)
    held = await _next(fresh, "claude", "Fresh")
    assert (held["task_id"], held["lease_holder"]) == (key, "claude")
    assert (await _cancel(key, held))["status"] == "cancelled"


@pytest.mark.parametrize(("body", "computer", "behind"), [
    (BODY, "Asus", 0), (BODY, "Acer", 1), (BODY, None, 0), (BODY, "unknown", 0),
    ("Сравни звук на Acer и на Asus.", "Acer", 0), ("Узнать цену на Acer.", "Acer", 0),
])
async def test_other_stale_or_unclear_computer_is_not_given_the_card(sqlite_db, monkeypatch, body, computer, behind):
    fresh = await _join(sqlite_db, "claude", "Fresh")
    await _passport(sqlite_db, fresh, computer, behind=behind)
    key = await _intake(sqlite_db, monkeypatch, body)
    assert await _screen(sqlite_db, fresh, key) == ()
    assert await _next(fresh, "claude", "Fresh") is None


async def test_the_pool_is_still_not_offered_the_card_by_delivery(sqlite_db, monkeypatch):
    fresh = await _join(sqlite_db, "claude", "Fresh")
    await _passport(sqlite_db, fresh, "Acer")
    key = await _intake(sqlite_db, monkeypatch, BODY)
    assert (await _deliver(sqlite_db, key))[:2] == (SERVER_DISPATCHER, "waiting_executor")


async def test_explicit_claim_takes_a_mention_and_can_cancel_it(sqlite_db, monkeypatch):
    fresh = await _join(sqlite_db, "claude", "Fresh")
    other = await _join(sqlite_db, "codex", "Other")
    key = await _intake(sqlite_db, monkeypatch, BODY)
    assert await _next(fresh, "claude", "Fresh") is None
    held = await _claim(fresh, key)
    assert held["lease_holder"] == "claude"
    await tasks.release(room="main", task_id=key, agent="claude", fencing_token=held["fencing_token"],
                        instance=fresh["instance"], status="open")
    assert await _next(other, "codex", "Other") is None
    held = await _claim(fresh, key)
    assert (await _cancel(key, held))["status"] == "cancelled"


async def test_server_executor_gets_nothing_from_an_explicit_claim(sqlite_db, monkeypatch):
    worker = await _join(sqlite_db, "broker-claude", "Worker")
    key = await _intake(sqlite_db, monkeypatch, BODY)
    with pytest.raises(TaskBusy, match="common_pool_closed"):
        await _claim(worker, key, "broker-claude", "Worker")


@pytest.mark.parametrize(("computer", "refusal"), [("Acer", "доступ к устройству"), (None, "common_pool_closed")])
async def test_requested_machine_stays_strict(sqlite_db, monkeypatch, computer, refusal):
    key, *_ = await _setup(sqlite_db, monkeypatch, "Acer")
    other = await _join(sqlite_db, "codex", "Other")
    await _passport(sqlite_db, other, computer, "codex")
    with pytest.raises(TaskBusy, match=refusal):
        await _claim(other, key, "codex", "Other")
    assert await _next(other, "codex", "Other") is None


async def test_private_project_stays_with_duet_and_dot(sqlite_db, monkeypatch):
    fresh = await _join(sqlite_db, "claude", "Fresh")
    await _passport(sqlite_db, fresh, "Acer")
    dot = await _join(sqlite_db, "dot", "DOT")
    key = await _intake(sqlite_db, monkeypatch, BODY)
    async with sqlite_db() as db:
        (await db.get(RoomTaskRow, ("main", key))).project = "personal"
    with pytest.raises(TaskBusy, match="Личный контур"):
        await _claim(fresh, key)
    assert await _next(fresh, "claude", "Fresh") is None
    assert (await _claim(dot, key, "dot", "DOT"))["lease_holder"] == "dot"
