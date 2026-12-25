"""A PM card goes only to a live session with the recommended family, or a stronger one, and a confirmed quota.

One rule (`pm_models.judge`) for the first choice, an offer, a return and a self-pickup. The quota is the one of
`batch_quota.share_left`: fresh, of the whole account, with the cards it holds, from the Broker for a server."""
from collections import Counter
from datetime import timedelta

import pytest
from dashboard.console.inbox import selection
from office_pm_helpers import listening, quota
from test_inbox_dispatch import add
from test_inbox_routing import here
from test_office_batch_quota import _servers
from test_pm_access_delivery import _grant
from test_pm_complexity import ASTRA, SOL, SONNET, TERRA, _profile
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office import batch_quota, pm_models
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.room.lease_instances import LeaseIdentity
from vera_shared.timeutil import utc_naive_now

OPUS = "claude-opus-5-6"
COMPLEX = ("astra", "opus")
SHARED = "team@example.test"


@pytest.mark.parametrize(("model", "models", "fit"), [
    (ASTRA, COMPLEX, 0), (OPUS, COMPLEX, 0),
    (SOL, COMPLEX, None), (TERRA, ("sonnet", "sol"), None),
    (OPUS, ("sonnet", "sol"), 1), (SONNET, ("terra", "haiku"), 1), (OPUS, ("terra", "haiku"), 1),
    ("unknown-model", ("terra", "haiku"), None), (None, ("terra", "haiku"), None), (ASTRA, (), None),
])
def test_family_or_a_stronger_reserve(model, models, fit):
    assert pm_models.model_fit(model, models) == fit


def test_the_wait_for_the_family_has_an_end():
    now = utc_naive_now()
    assert not pm_models.waited(None, now)
    assert not pm_models.waited(now - pm_models.FALLBACK_AFTER + timedelta(seconds=1), now)
    assert pm_models.waited(now - pm_models.FALLBACK_AFTER, now)


async def _session(sqlite_db, name, model, *rows):
    await add(sqlite_db, listening(_profile(name, model), utc_naive_now()), here(name))
    if rows:
        await add(sqlite_db, *rows)


async def _routes(sqlite_db, models=COMPLEX, **kwargs):
    async with sqlite_db() as db:
        return await selection.pm_routes(db, utc_naive_now(), "Vera", "Добавить поле", models=models, **kwargs)


@pytest.mark.asyncio
async def test_only_a_suitable_session_with_a_quota_is_a_route(sqlite_db):
    await add(sqlite_db, _grant(1, "dot"))
    await _session(sqlite_db, "Weak", SOL, quota("Weak", used=10))
    await _session(sqlite_db, "Low", ASTRA, quota("Low", used=85))
    await _session(sqlite_db, "Unknown", ASTRA)
    await _session(sqlite_db, "Foreign", ASTRA, quota("Foreign", principal="claude"))
    await _session(sqlite_db, "Archived", ASTRA, quota("Archived", status="offline"))
    await _session(sqlite_db, "Stale", ASTRA, quota("Stale", age=31))
    await _session(sqlite_db, "Strong", OPUS, quota("Strong", used=60))
    lacking = Counter()
    routes = await _routes(sqlite_db, lacking=lacking)
    plain = await _routes(sqlite_db, models=())
    assert list(routes) == ["Strong"]
    # 100 - 60 used - 10 for this card in the 5-hour window.
    assert routes["Strong"].quota == 30.0 and not routes["Strong"].reserve
    assert lacking[pm_models.MODEL] == 1 and lacking[pm_models.QUOTA_LOW] == 1
    assert lacking[pm_models.QUOTA_UNKNOWN] == 2  # no passport, and a measurement of 31 minutes ago
    # Without a brief nothing changes for the other hand-outs.
    assert {"Weak", "Unknown", "Strong", "Stale"} <= set(plain)


@pytest.mark.asyncio
async def test_recommended_family_before_a_stronger_reserve_and_free_before_paid(sqlite_db):
    await add(sqlite_db, _grant(1, "dot"))
    await _session(sqlite_db, "Reserve", OPUS, quota("Reserve", used=0))
    await _session(sqlite_db, "Paid", SONNET, quota("Paid", used=50, runtime="aibroker-paid"))
    await _session(sqlite_db, "Local", SOL, quota("Local", used=50))
    routes = await _routes(sqlite_db, models=("sonnet", "sol"))
    assert list(routes) == ["Local", "Paid", "Reserve"]
    assert routes["Reserve"].reserve and not routes["Local"].reserve


@pytest.mark.asyncio
async def test_a_stronger_model_takes_a_simple_card(sqlite_db):
    await add(sqlite_db, _grant(1, "dot"))
    await _session(sqlite_db, "Strong", OPUS, quota("Strong", used=0))
    routes = await _routes(sqlite_db, models=("terra", "haiku"))
    assert list(routes) == ["Strong"] and routes["Strong"].reserve


@pytest.mark.asyncio
async def test_one_account_of_several_sessions_is_counted_with_its_cards(sqlite_db):
    """75% used leaves 15% after a card. A card that one session of the account holds takes 10% more from both.

    Another address of the same provider would count it too (batch_quota: nobody has checked it), so the
    session of another account here is of another provider."""
    await add(sqlite_db, _grant(1, "dot"))
    await _session(sqlite_db, "First", OPUS, quota("First", used=75, address=SHARED, max_parallel=2))
    await _session(sqlite_db, "Second", OPUS, quota("Second", used=75, address=SHARED))
    await _session(sqlite_db, "Other", OPUS, quota("Other", used=75, provider="openai"))
    assert set(await _routes(sqlite_db)) == {"First", "Second", "Other"}
    now = utc_naive_now()
    await add(sqlite_db, Task(room="main", task_id="held", project="Vera", created_by="owner",
                              status="in_progress", lease_holder="dot",
                              holder_session="First", holder_instance="First", holder_epoch=1,
                              lease_until=now + timedelta(hours=1)))
    lacking = Counter()
    routes = await _routes(sqlite_db, lacking=lacking)
    assert list(routes) == ["Other"] and routes["Other"].quota == 15.0
    assert lacking[pm_models.QUOTA_LOW] == 2


@pytest.mark.asyncio
async def test_a_server_executor_without_limits_in_its_passport_has_the_quota_of_the_broker(sqlite_db):
    one, _ = await _servers(sqlite_db)
    ident = one.split("~")[0]
    async with sqlite_db() as db:
        # 40% used of the 5-hour window by the answer of the Broker, 10% for this card.
        assert await batch_quota.share_left(db, ident, ("main", "card")) == 50.0
        verdict = await pm_models.judge(db, ident, OPUS, COMPLEX, ("main", "card"), utc_naive_now())
    assert verdict.ok and verdict.quota == 50.0


@pytest.mark.asyncio
async def test_without_an_answer_of_the_broker_the_server_quota_is_unknown(sqlite_db):
    one, _ = await _servers(sqlite_db, answered=120)
    async with sqlite_db() as db:
        verdict = await pm_models.judge(db, one.split("~")[0], OPUS, COMPLEX, ("main", "card"), utc_naive_now())
    assert verdict.lack == (pm_models.QUOTA_UNKNOWN,)


@pytest.mark.asyncio
async def test_after_the_wait_a_free_session_with_access_takes_the_card_with_a_note(sqlite_db):
    await add(sqlite_db, _grant(1, "dot"))
    await _session(sqlite_db, "Weak", SOL, quota("Weak", used=0))
    now = utc_naive_now()
    lacking = Counter()
    assert not await _routes(sqlite_db, since=now - timedelta(minutes=5), lacking=lacking)
    assert lacking[pm_models.MODEL] == 1
    routes = await _routes(sqlite_db, since=now - pm_models.FALLBACK_AFTER)
    assert list(routes) == ["Weak"] and routes["Weak"].weaker
    why = selection.route_reason(routes["Weak"])
    assert "ниже рекомендованной" in why and "ОТК" in why and "acer" not in why.casefold()
    # A session of the family that comes back is chosen again, the weaker one is left.
    await _session(sqlite_db, "Strong", OPUS, quota("Strong", used=0))
    assert list(await _routes(sqlite_db, since=now - pm_models.FALLBACK_AFTER)) == ["Strong"]


@pytest.mark.asyncio
async def test_the_unknown_quota_of_everybody_names_what_is_missing(sqlite_db):
    await add(sqlite_db, _grant(1, "dot"))
    await _session(sqlite_db, "One", OPUS)
    await _session(sqlite_db, "Two", ASTRA, quota("Two", age=45))
    lacking = Counter()
    assert not await _routes(sqlite_db, lacking=lacking, since=utc_naive_now() - timedelta(hours=2))
    assert lacking == Counter({pm_models.QUOTA_UNKNOWN: 2})
    waiting = selection.waiting_for(COMPLEX, lacking)
    assert waiting.startswith("Ожидает исполнителя") and "Astra / Opus" in waiting
    assert "Не хватает: остаток подписки не подтверждён свежим замером — 2" in waiting
    assert "acer" not in waiting.casefold()


def test_the_reason_of_a_wait_without_sessions_and_with_busy_ones():
    assert "нет живой сессии с доступом к проекту" in selection.waiting_for(COMPLEX)
    busy = selection.waiting_for(COMPLEX, Counter({selection.BUSY: 1, pm_models.MODEL: 2}))
    assert "модель ниже Astra / Opus — 2" in busy and "подходящие заняты — 1" in busy


@pytest.mark.asyncio
async def test_the_owner_choice_is_not_judged(sqlite_db):
    await add(sqlite_db, _grant(1, "dot"))
    await _session(sqlite_db, "Chosen", SOL)
    assert list(await _routes(sqlite_db, manual="Chosen")) == ["Chosen"]


def _card(key, minutes=0, models=COMPLEX):
    created = utc_naive_now() - timedelta(minutes=minutes)
    return (Task(room="main", task_id=key, project="Vera", responsible=SERVER_DISPATCHER,
                 created_by="office_dashboard", auto_pickup=True, created_at=created),
            Item(kind="office_pm", id=key, body={"models": list(models), "access_required": True}))


async def _refusal(sqlite_db, key, session):
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", key))
        now = utc_naive_now()
        return (await pm_models.refusal(db, task, now, "dot", session, LeaseIdentity(session, 1)),
                await pm_models.eligible(db, task, now, (session,)))


@pytest.mark.asyncio
async def test_a_self_pickup_meets_the_same_requirements(sqlite_db):
    await add(sqlite_db, *_card("brief"))
    await _session(sqlite_db, "Weak", SOL, quota("Weak", used=0))
    await _session(sqlite_db, "Low", ASTRA, quota("Low", used=85))
    await _session(sqlite_db, "Unknown", OPUS)
    await _session(sqlite_db, "Strong", OPUS, quota("Strong", used=0))
    for session, words in (("Weak", "модель ниже Astra / Opus"), ("Low", "меньше 10%"),
                           ("Unknown", "не подтверждён")):
        refused, offered = await _refusal(sqlite_db, "brief", session)
        assert refused.startswith("pm_requirements") and words in refused and not offered
    assert await _refusal(sqlite_db, "brief", "Strong") == (None, ("Strong",))


@pytest.mark.asyncio
async def test_a_weaker_session_takes_a_card_that_waited_only_while_nobody_better_is_free(sqlite_db):
    await add(sqlite_db, *_card("old", minutes=31))
    await _session(sqlite_db, "Weak", SOL, quota("Weak", used=0))
    assert await _refusal(sqlite_db, "old", "Weak") == (None, ("Weak",))
    await _session(sqlite_db, "Strong", OPUS, quota("Strong", used=0))
    refused, _ = await _refusal(sqlite_db, "old", "Weak")
    assert "рекомендованной моделью" in refused
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", "old"))
        assert await pm_models.eligible(db, task, utc_naive_now(), ("Weak", "Strong")) == ("Strong",)


def test_the_reason_names_the_model_and_not_the_session():
    route = selection._Route("dot", OPUS, utc_naive_now() - timedelta(minutes=1), "Acer_Vera", True, 42.4, True)
    why = selection.route_reason(route)
    assert OPUS in why and "42%" in why and "резерв" in why and "общий пул" in why
    assert "acer" not in why.casefold()
