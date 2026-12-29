"""A PM card always finds a live session with access. The brief orders the candidates, it does not leave them out.

One rule (`pm_model_fit.judge`) for the first choice, an offer, a return and a self-pickup. Only no access, no
connection and a quota that is surely below 5% after the card leave a session out. An unknown quota, an old
measurement, a weaker or an unknown model only put it lower. The quota is the one of `batch_quota.share_left`:
fresh, of the whole account, with the cards it holds, from the Broker for a server."""
from collections import Counter
from datetime import timedelta

import pytest
from dashboard.absent_responsible import replace_absent
from dashboard.console.inbox.delivery_recovery import recheck_delivery
from office_pm_helpers import listening, quota
from test_inbox_dispatch import add
from test_inbox_routing import here
from test_office_batch_quota import _servers
from test_open_pool import _join
from test_pm_access_delivery import _grant
from test_pm_complexity import ASTRA, SOL, SONNET, TERRA, _profile
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_offers import OfficeOfferRow as Offer
from vera_shared.db.models_office_registry import OfficeExecutorReportRow as Report
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.inbox.delivery import selection
from vera_shared.inbox.limits import DELIVERY, stamp
from vera_shared.office import (
    batch_quota,
    pm_access,
    pm_executor_selection,
    pm_lease_refusal,
    pm_model_fit,
)
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.pm_owner_choice import (
    CHOOSING,
    ISSUED,
    PM_WAITING_ASSIGNEE,
    PM_WAITING_PICK,
)
from vera_shared.office.pm_recovery import recover
from vera_shared.room import task_queue, tasks
from vera_shared.room.lease_check import LeaseIdentity
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

OPUS = "claude-opus-5-6"
FABLE = "claude-fable-5"
HAIKU = "claude-haiku-5-5"
ODD = "Claude Opus 4.1 (1M context)"  # an unusual spelling of a known family
PR = [{"kind": "url", "ref": "https://github.com/o/r/pull/1"}]
SIMPLE, STANDARD, COMPLEX = (pm_model_fit.CLASSES[level] for level in ("simple", "standard", "complex"))
SHARED = "team@example.test"
F, S, W, U = pm_model_fit.FAMILY, pm_model_fit.STRONGER, pm_model_fit.WEAKER, pm_model_fit.UNKNOWN_MODEL


@pytest.mark.parametrize(("model", "models", "fit"), [
    (ASTRA, COMPLEX, F), (OPUS, COMPLEX, F), (ODD, COMPLEX, F), ("opus", COMPLEX, F),
    ("codex-sub/gpt-6.2-sol-high", STANDARD, F), ("claude-sonnet-4-5-20250929", STANDARD, F),
    (SOL, COMPLEX, W), (TERRA, STANDARD, W),
    (OPUS, STANDARD, S), (SONNET, SIMPLE, S), (OPUS, SIMPLE, S),
    ("unknown-model", SIMPLE, U), (None, SIMPLE, U), ("claude-sonnet-5-5-opus", COMPLEX, U), (ASTRA, (), F),
    # Fable stands above every class: a stronger reserve, never below Haiku.
    (FABLE, COMPLEX, S), ("claude-fable-5-2", COMPLEX, S), (FABLE, SIMPLE, S), ("Claude Fable 5.2", STANDARD, S),
    # A bare gpt-6.1 ranks as the weakest family it may be, Terra, and not as an unknown model.
    ("gpt-6.1", SIMPLE, F), ("gpt-6.1", STANDARD, W), ("codex-sub/gpt-6.1", COMPLEX, W),
    ("gpt-6.10", SIMPLE, U), ("gpt-6.1-sol-opus", COMPLEX, U),
])
def test_the_model_only_ranks(model, models, fit):
    assert pm_model_fit.model_fit(model, models) == fit


def test_fable_is_a_family_and_a_bare_gpt_is_not():
    """family is read by others too (pm_presence): it names only what the ID names."""
    assert pm_model_fit.family("claude-fable-5") == pm_model_fit.family("claude-fable-5-2") == "fable"
    assert pm_model_fit.family("gpt-6.1") is None and pm_model_fit.family("gpt-6.1-sol") == "sol"
    assert "fable" not in {name for names in pm_model_fit.CLASSES.values() for name in names}


async def _session(sqlite_db, name, model, *rows):
    await add(sqlite_db, listening(_profile(name, model), utc_naive_now()), here(name))
    if rows:
        await add(sqlite_db, *rows)


async def _routes(sqlite_db, models=COMPLEX, **kwargs):
    async with sqlite_db() as db:
        return await selection.pm_routes(db, utc_naive_now(), "Vera", "Добавить поле", models=models, **kwargs)


def _bare(instance_id):
    """A registration whose passport has no limits: no get_usage measurement at all."""
    return Reg(executor_id=instance_id, principal="dot", epoch=1, runtime="Room MCP", machine="box")


async def _as_in_life(sqlite_db):
    """Sessions as they are: most without a fresh measurement, one with an unusual model name, one without a
    declared model at all, one whose subscription is surely exhausted."""
    await add(sqlite_db, _grant(1, "dot"))
    await _session(sqlite_db, "NoMeasure", SOL, _bare("NoMeasure"))
    await _session(sqlite_db, "Stale", ASTRA, quota("Stale", age=45))
    await _session(sqlite_db, "Plain", None, _bare("Plain"))
    await _session(sqlite_db, "Odd", ODD, quota("Odd", used=20))
    await _session(sqlite_db, "Low", OPUS, quota("Low", used=86))


@pytest.mark.asyncio
@pytest.mark.parametrize(("models", "first"), [(SIMPLE, "Odd"), (STANDARD, "NoMeasure"), (COMPLEX, "Odd")])
async def test_a_card_of_every_complexity_gets_an_executor(sqlite_db, models, first):
    await _as_in_life(sqlite_db)
    lacking = Counter()
    routes = await _routes(sqlite_db, models=models, lacking=lacking)
    # The model first, then a known quota: the unusual name is read, the recommended family without a
    # measurement goes before a stronger reserve with one. Nobody with access and a connection is left out.
    assert list(routes)[0] == first and routes["Odd"].quota == 70.0
    assert set(routes) == {"Odd", "NoMeasure", "Stale", "Plain", "Low"}
    assert list(routes)[-1] == "Plain" and routes["Plain"].model is None
    assert not lacking


@pytest.mark.asyncio
async def test_a_complex_card_prefers_its_family_and_a_known_quota(sqlite_db):
    await _as_in_life(sqlite_db)
    routes = await _routes(sqlite_db)
    assert list(routes) == ["Odd", "Stale", "Low", "NoMeasure", "Plain"]
    why = selection.route_reason(routes["NoMeasure"])
    assert "ниже рекомендованной" in why and "ОТК" not in why and "не подтверждён" in why
    assert "acer" not in why.casefold()
    assert "не распознано" in selection.route_reason(routes["Plain"])


@pytest.mark.asyncio
async def test_without_any_measurement_the_card_still_gets_an_executor(sqlite_db):
    await add(sqlite_db, _grant(1, "dot"))
    await _session(sqlite_db, "One", OPUS, _bare("One"))
    await _session(sqlite_db, "Two", SOL, quota("Two", age=45))
    for models in (SIMPLE, STANDARD, COMPLEX):
        assert set(await _routes(sqlite_db, models=models)) == {"One", "Two"}
    assert list(await _routes(sqlite_db))[0] == "One"


@pytest.mark.asyncio
async def test_recommended_family_before_a_stronger_reserve_and_free_before_paid(sqlite_db):
    await add(sqlite_db, _grant(1, "dot"))
    await _session(sqlite_db, "Reserve", OPUS, quota("Reserve", used=0))
    await _session(sqlite_db, "Paid", SONNET, quota("Paid", used=50, runtime="aibroker-paid"))
    await _session(sqlite_db, "Local", SOL, quota("Local", used=50))
    routes = await _routes(sqlite_db, models=STANDARD)
    assert list(routes) == ["Local", "Paid", "Reserve"]
    assert routes["Reserve"].reserve and not routes["Local"].reserve


@pytest.mark.asyncio
async def test_a_busy_session_waits_and_a_free_one_takes_the_card(sqlite_db):
    await add(sqlite_db, _grant(1, "dot"))
    await _session(sqlite_db, "Busy", OPUS, quota("Busy", used=0))
    await _session(sqlite_db, "Free", SOL, quota("Free", used=0))
    now = utc_naive_now()
    await add(sqlite_db, Task(room="main", task_id="held", project="Vera", created_by="owner",
                              status="in_progress", lease_holder="dot", holder_session="Busy",
                              holder_instance="Busy", holder_epoch=1, lease_until=now + timedelta(hours=1)))
    lacking = Counter()
    assert list(await _routes(sqlite_db, lacking=lacking)) == ["Free"]
    assert lacking[selection.BUSY] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("given", ["leased", "asked"])
@pytest.mark.parametrize(("mode", "refs", "first"), [("on", PR, "Second"), ("on", [], "First"), ("off", PR, "First")])
async def test_pm_gives_related_cards_to_one_session(sqlite_db, monkeypatch, given, mode, refs, first):
    """Among equal models. A better model still goes first, and a session without a free slot takes nothing."""
    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    await add(sqlite_db, _grant(1, "dot"))
    for name in ("Second", "First"):  # of two equal ones the later seen goes first
        await _session(sqlite_db, name, OPUS, quota(name, used=0))
    async with sqlite_db() as db:
        (await db.get(Reg, "Second")).max_parallel = 3
    held = {"status": "in_progress", "lease_holder": "dot", "holder_session": "Second", "holder_instance": "Second",
            "holder_epoch": 1, "lease_until": utc_naive_now() + timedelta(hours=1)}
    await add(sqlite_db, Task(room="main", task_id="mate", project="Vera", created_by="owner", refs=PR,
                              **(held if given == "leased" else {"status": "open", "responsible": "Second"})),
              Task(room="main", task_id="new", project="Vera", created_by="owner", refs=refs))
    assert next(iter(await _routes(sqlite_db, skip_task="new"))) == first
    await _session(sqlite_db, "Weak", SOL, quota("Weak", used=0))
    assert list(await _routes(sqlite_db, skip_task="new"))[-1] == "Weak"


@pytest.mark.asyncio
async def test_one_account_of_several_sessions_is_counted_with_its_cards(sqlite_db):
    """76% used leaves 14% after a card. A card that one session of the account holds takes 10% more from both.

    Another address of the same provider would count it too (batch_quota: nobody has checked it), so the
    session of another account here is of another provider."""
    await add(sqlite_db, _grant(1, "dot"))
    await _session(sqlite_db, "First", OPUS, quota("First", used=76, address=SHARED, max_parallel=2))
    await _session(sqlite_db, "Second", OPUS, quota("Second", used=76, address=SHARED))
    await _session(sqlite_db, "Other", OPUS, quota("Other", used=76, provider="openai"))
    assert set(await _routes(sqlite_db)) == {"First", "Second", "Other"}
    now = utc_naive_now()
    await add(sqlite_db, Task(room="main", task_id="held", project="Vera", created_by="owner",
                              status="in_progress", lease_holder="dot",
                              holder_session="First", holder_instance="First", holder_epoch=1,
                              lease_until=now + timedelta(hours=1)))
    lacking = Counter()
    routes = await _routes(sqlite_db, lacking=lacking)
    assert list(routes)[0] == "Other" and routes["Other"].quota == 14.0
    assert {routes[name].quota for name in ("First", "Second")} == {4.0} and not lacking[pm_model_fit.QUOTA_LOW]


@pytest.mark.asyncio
async def test_a_report_without_limits_does_not_erase_the_measurement(sqlite_db):
    """The session sent its passport without get_usage. The measurement of 10 minutes ago still holds."""
    await add(sqlite_db, _grant(1, "dot"))
    await _session(sqlite_db, "Keeps", OPUS, quota("Keeps", used=30, age=10))
    async with sqlite_db() as db:
        reg = await db.get(Reg, "Keeps")
        account = {"provider": reg.account_provider, "label": reg.account_label}
        measured, at = reg.limits, utc_naive_now()
        db.add(Report(executor_id="Keeps", at=at - timedelta(minutes=10), body={
            "account": account, "broker_account": None, "limits": measured, "limits_source": "get_usage"}))
        db.add(Report(executor_id="Keeps", at=at, body={
            "account": account, "broker_account": None, "limits": None, "limits_source": "unknown"}))
        reg.limits = reg.limits_source = reg.limits_measured_at = None
        await db.commit()
    async with sqlite_db() as db:
        assert await batch_quota.share_left(db, "Keeps", ("main", "card")) == 60.0
        # Limits of another account in the journal are never taken back.
        (await db.get(Reg, "Keeps")).account_label = "new@example.test"
        await db.flush()
        assert await batch_quota.share_left(db, "Keeps", ("main", "card")) is None


@pytest.mark.asyncio
async def test_a_server_executor_without_limits_in_its_passport_has_the_quota_of_the_broker(sqlite_db):
    one, _ = await _servers(sqlite_db)
    ident = one.split("~")[0]
    async with sqlite_db() as db:
        # 40% used of the 5-hour window by the answer of the Broker, 10% for this card.
        assert await batch_quota.share_left(db, ident, ("main", "card")) == 50.0
        # Without a declared model it is ranked last, and still a candidate.
        verdict = await pm_model_fit.judge(db, ident, None, COMPLEX, ("main", "card"))
    assert verdict.ok and verdict.quota == 50.0 and verdict.rank == (U, 0, False)


@pytest.mark.asyncio
async def test_without_an_answer_of_the_broker_the_server_quota_is_unknown_and_still_ok(sqlite_db):
    one, _ = await _servers(sqlite_db, answered=120)
    async with sqlite_db() as db:
        verdict = await pm_model_fit.judge(db, one.split("~")[0], OPUS, COMPLEX, ("main", "card"))
    assert verdict.ok and verdict.lack == (pm_model_fit.QUOTA_UNKNOWN,) and verdict.rank == (F, 0, True)


def test_the_reason_of_a_wait_without_sessions_and_with_busy_ones():
    nobody = selection.waiting_for(COMPLEX)
    assert nobody.startswith("Ожидает исполнителя") and "нет живой сессии с доступом к проекту" in nobody
    busy = selection.waiting_for(COMPLEX, Counter({selection.BUSY: 1, pm_model_fit.QUOTA_LOW: 2}))
    assert "меньше 5% подписки — 2" in busy and "подходящие заняты — 1" in busy
    assert "Astra / Opus" in busy and "acer" not in busy.casefold()


@pytest.mark.parametrize("project", ["personal", "family"])
def test_private_wait_keeps_retry_and_restricted_recipients(project):
    from dashboard.console.office_pm import waiting_reason

    row = {"project": project, "title": "Проверка", "goal": "Сверить", "models": ["sol", "sonnet"]}
    reason = waiting_reason(row, Counter({selection.BUSY: 1}))
    assert reason.count("Подбор повторится автоматически.") == 1
    assert "только Дуэт и DOT" in reason
    assert pm_lease_refusal.waiting(True) in reason


def test_sim_wait_mentions_auto_retry_once_and_keeps_the_actual_shortage():
    from dashboard.console.office_pm import waiting_reason

    row = {"project": "SIM", "title": "Проверка выпуска", "goal": "Сверить код PR #311",
           "models": ["sol", "sonnet"]}
    reason = waiting_reason(row, Counter({selection.BUSY: 1}))
    assert reason.count("Подбор повторится автоматически.") == 1
    assert "подходящие заняты — 1" in reason and "Sol / Sonnet" in reason
    assert "5% подписки" in reason and "доступом к проекту" in reason
    assert pm_lease_refusal.waiting() in reason


@pytest.mark.asyncio
async def test_the_owner_choice_is_not_judged(sqlite_db):
    await add(sqlite_db, _grant(1, "dot"))
    await _session(sqlite_db, "Chosen", SOL, quota("Chosen", used=86))
    assert list(await _routes(sqlite_db, manual="Chosen")) == ["Chosen"]


def _card(key, minutes=0, models=COMPLEX, **fields):
    created = utc_naive_now() - timedelta(minutes=minutes)
    return (Task(room="main", task_id=key, project="Vera", responsible=SERVER_DISPATCHER,
                 created_by="office_dashboard", auto_pickup=True, created_at=created, **fields),
            Item(kind="office_pm", id=key, body={"models": list(models), "access_required": True}))


async def _refusal(sqlite_db, key, session, agent="dot", offered=None, explicit=False):
    async with sqlite_db() as db:
        task = await db.get(Task, ("main", key))
        now = utc_naive_now()
        return (await pm_lease_refusal.refusal(
                    db, task, now, agent, session, LeaseIdentity(session, 1), explicit=explicit),
                await pm_executor_selection.eligible(db, task, now, offered or (session,)))


@pytest.mark.asyncio
async def test_a_self_pickup_follows_the_same_order(sqlite_db):
    await add(sqlite_db, _grant(1, "dot"), *_card("brief"))
    await _session(sqlite_db, "Weak", SOL, quota("Weak", used=0))
    await _session(sqlite_db, "Low", ASTRA, quota("Low", used=86))
    await _session(sqlite_db, "Strong", OPUS, quota("Strong", used=0))
    # The low rest of a session puts it lower in the offers and does not stop its own claim.
    assert await _refusal(sqlite_db, "brief", "Low", offered=("Low", "Strong")) == (None, ("Strong", "Low"))
    # A weaker session leaves a fresh card to the better free one, it is offered after it.
    refused, offered = await _refusal(sqlite_db, "brief", "Weak", offered=("Weak", "Strong"))
    assert refused.startswith("pm_requirements") and "лучше подходит" in refused
    assert offered == ("Strong", "Weak")
    # A session that names the card itself takes it at once.
    assert (await _refusal(sqlite_db, "brief", "Weak", explicit=True))[0] is None
    assert await _refusal(sqlite_db, "brief", "Strong") == (None, ("Strong",))


@pytest.mark.asyncio
async def test_a_card_without_a_better_free_session_goes_to_anybody_with_access(sqlite_db):
    """No measurement, an unknown model, a weaker one: the card is taken, it does not stop."""
    await add(sqlite_db, _grant(1, "dot"), *_card("alone"), *_card("old", minutes=31))
    await _session(sqlite_db, "Unknown", None)
    assert await _refusal(sqlite_db, "alone", "Unknown") == (None, ("Unknown",))
    await _session(sqlite_db, "Weak", SOL, quota("Weak", used=0))
    await _session(sqlite_db, "Strong", OPUS, quota("Strong", used=0))
    # After FALLBACK_AFTER the weaker one takes the card even while the better one is free.
    assert (await _refusal(sqlite_db, "old", "Weak"))[0] is None
    # A better session that is busy does not hold the card.
    now = utc_naive_now()
    await add(sqlite_db, Task(room="main", task_id="held", project="Vera", created_by="owner",
                              status="in_progress", lease_holder="dot", holder_session="Strong",
                              holder_instance="Strong", holder_epoch=1, lease_until=now + timedelta(hours=1)))
    assert (await _refusal(sqlite_db, "alone", "Weak"))[0] is None


@pytest.mark.asyncio
async def test_the_model_goes_before_a_fresh_measurement(sqlite_db):
    """Haiku with a fresh measurement does not take a complex card before Opus whose measurement is old."""
    await add(sqlite_db, _grant(1, "dot"), *_card("hard"))
    await _session(sqlite_db, "Haiku", HAIKU, quota("Haiku", used=0))
    await _session(sqlite_db, "Opus", OPUS, quota("Opus", used=0, age=45))
    routes = await _routes(sqlite_db)
    assert list(routes) == ["Opus", "Haiku"] and routes["Opus"].quota is None
    refused, offered = await _refusal(sqlite_db, "hard", "Haiku", offered=("Haiku", "Opus"))
    assert refused.startswith("pm_requirements") and "лучше подходит" in refused
    assert offered == ("Opus", "Haiku")
    assert (await _refusal(sqlite_db, "hard", "Opus"))[0] is None


@pytest.mark.asyncio
async def test_fable_is_not_left_below_haiku(sqlite_db):
    await add(sqlite_db, _grant(1, "dot"), *_card("fable"))
    await _session(sqlite_db, "Haiku", HAIKU, quota("Haiku", used=0))
    await _session(sqlite_db, "Fable", "claude-fable-5-2", quota("Fable", used=0))
    assert list(await _routes(sqlite_db)) == ["Fable", "Haiku"]
    assert (await _refusal(sqlite_db, "fable", "Fable"))[0] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("check", ["screen", "withheld"])
async def test_a_better_session_that_would_not_get_the_card_does_not_make_it_wait(sqlite_db, monkeypatch, check):
    """The rule of eligible (`pm_executor_selection.admitted`) decides who is better and free, not a copy of it."""
    from vera_shared.office import common_pool, fitness

    async def screen(db, task, ranked, now):
        return tuple(one for one in ranked if one != "Strong")

    async def withheld(db, task, ident):
        return fitness.Needs(code=ident == "Strong")

    if check == "screen":
        monkeypatch.setattr(common_pool, "screen", screen)
    else:
        monkeypatch.setattr(fitness, "withheld", withheld)
    await add(sqlite_db, _grant(1, "dot"), *_card("fresh"))
    await _session(sqlite_db, "Weak", SOL, quota("Weak", used=0))
    await _session(sqlite_db, "Strong", OPUS, quota("Strong", used=0))
    assert await _refusal(sqlite_db, "fresh", "Weak", offered=("Weak", "Strong")) == (None, ("Weak",))


@pytest.mark.asyncio
async def test_a_server_executor_without_a_passport_takes_a_card(sqlite_db, monkeypatch):
    async def granted(db, project, principal, ident, now):
        return False  # its access to the project is the subject of test_pm_access_delivery

    monkeypatch.setattr(pm_access, "server_barred", granted)
    one, _ = await _servers(sqlite_db)
    ident = one.split("~")[0]
    async with sqlite_db() as db:
        inst = await db.get(Instance, ident)
        inst.label, inst.last_seen_at = "Server_Claude", utc_naive_now()
        (await db.get(Reg, ident)).last_seen_at = inst.last_seen_at  # a registration without a passport
        epoch = inst.epoch
    for level, models in (("s", SIMPLE), ("m", STANDARD), ("c", COMPLEX)):
        await add(sqlite_db, *_card("server-" + level, models=models))
        async with sqlite_db() as db:
            task = await db.get(Task, ("main", "server-" + level))
            now = utc_naive_now()
            who = LeaseIdentity(ident, epoch)
            assert await pm_lease_refusal.refusal(db, task, now, "broker-claude", None, who) is None
            assert await pm_executor_selection.eligible(db, task, now, (ident,)) == (ident,)


@pytest.mark.asyncio
async def test_a_personal_card_keeps_its_own_rule(sqlite_db):
    """Only Duet and DOT, and the brief does not judge them: the personal circuit is not touched."""
    await add(sqlite_db, *_card("own", personal=True))
    await add(sqlite_db, listening(_profile("DOT", SOL), utc_naive_now()), here("DOT"))
    await _session(sqlite_db, "Strong", OPUS, quota("Strong", used=0))
    assert await _refusal(sqlite_db, "own", "DOT", offered=("Strong", "DOT")) == (None, ("DOT",))


async def _taken(sqlite_db, who, agent="dot"):
    """The real queue request of a registered session."""
    got = await task_queue.next_task(room="main", agent=agent, session=who[1], instance=who[0], lease_seconds=120,
                                     project=None, account=None)
    return got and got["task_id"]


async def _live(sqlite_db, name, model, *, listens=True, principal="dot", **passport):
    info = {"executor_model": model} if model else {}
    joined = await register_instance(principal=principal, label=name, session=name, client_info=info)
    async with sqlite_db() as db:
        inst = await db.get(Instance, joined["instance_id"])
        if listens:
            listening(inst, utc_naive_now())
        db.add(quota(inst.instance_id, principal, epoch=inst.epoch, **{"used": 0, **passport}))
        await db.commit()
    return joined["instance"], name


@pytest.mark.asyncio
@pytest.mark.parametrize(("why", "takes"), [
    ("reachable", None), ("silent", "c"), ("coordinator", "c"), ("declined", "c"), ("no grant, no pool", "c")])
@pytest.mark.parametrize("project", ["muai", "sniffer"])
async def test_nobody_waits_for_a_session_that_the_choice_would_not_send_the_card_to(
        sqlite_db, project, why, takes):
    """`pm_reach` answers both the choice and the wait, so they name the same sessions."""
    weak = await _live(sqlite_db, "Weak", SOL)
    name = "PM_Astra_Acer" if why == "coordinator" else "Strong"
    strong = await _live(sqlite_db, name, ASTRA, listens=why != "silent", provider="openai",
                         principal="claude" if why.startswith("no grant") else "dot")
    card, brief = _card("c")
    card.project = project
    grant = _grant(1, "dot")
    grant.project = project
    await add(sqlite_db, grant, card, brief)
    if why == "silent":  # a message is no proof of a listener
        await add(sqlite_db, here("Strong"))
    if why == "declined":
        now = utc_naive_now()
        await add(sqlite_db, Offer(offer_id="no", room="main", task_id="c", executor_id=strong[0].split("~")[0],
                                   round=1, offer_epoch=1, state="declined", expires_at=now, answered_at=now))
    async with sqlite_db() as db:
        routes = await selection.pm_routes(db, utc_naive_now(), project, "Добавить поле", models=COMPLEX,
                                           skip_task="c", common_pool=True)
    assert (name in routes) == (takes is None) and "Weak" in routes
    assert await _taken(sqlite_db, weak) == takes


async def _entries(sqlite_db, name, *models):
    """Records of one name, the oldest first: `room_instance_hello(label=...)` leaves one without a model."""
    idents, now = [], utc_naive_now()
    for number, model in enumerate(models):
        joined = await register_instance(principal="dot", label=None, client_info={})
        idents.append(joined["instance_id"])
        async with sqlite_db() as db:
            inst = await db.get(Instance, joined["instance_id"])
            at = now - timedelta(minutes=len(models) - number)
            inst.label, inst.last_seen_at = name, at
            inst.client_info = {"session": name, **({"executor_model": model} if model else {})}
            listening(inst, at)
            await db.commit()
    return idents


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["DOT", "Plain"])
@pytest.mark.parametrize(("models", "stands"), [
    ((None, SOL), 1), ((SOL, None), 0), ((None, SOL, None), 1), ((None, None), 1), ((SOL, ASTRA), None)])
async def test_an_entry_without_a_model_does_not_hide_the_session_of_its_name(sqlite_db, name, models, stands):
    await add(sqlite_db, _grant(1, "dot"))
    idents = await _entries(sqlite_db, name, *models)
    routes = await _routes(sqlite_db)
    if stands is None:  # two sessions with a declared model: nobody knows which one would answer
        assert name not in routes
    else:
        assert (routes[name].instance_id, routes[name].model) == (idents[stands], models[stands])


@pytest.mark.asyncio
async def test_a_better_session_of_the_common_pool_is_waited_for(sqlite_db):
    weak = await _live(sqlite_db, "Weak", TERRA)
    await _join(sqlite_db, "claude", "Pooled")  # Sonnet, asks for shared work
    await add(sqlite_db, *_card("c", models=STANDARD))
    assert await _taken(sqlite_db, weak) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "on"])
async def test_a_better_session_with_an_old_measurement_is_waited_for_in_any_mode(sqlite_db, monkeypatch, mode):
    """The queue gives a card to a session whose measurement is old, so the weaker one leaves it."""
    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    weak = await _live(sqlite_db, "Weak", SOL)
    strong = await _live(sqlite_db, "Strong", ASTRA, age=45, provider="openai")
    await add(sqlite_db, _grant(1, "dot"), *_card("c"))
    assert await _taken(sqlite_db, weak) is None and await _taken(sqlite_db, strong) == "c"


@pytest.mark.asyncio
async def test_of_two_weaker_models_the_nearer_one_is_first(sqlite_db):
    """Without Opus a complex card goes to Sonnet, whose measurement is old, before a fresh Haiku."""
    haiku = await _live(sqlite_db, "Haiku", HAIKU)
    sonnet = await _live(sqlite_db, "Sonnet", SONNET, age=45, provider="openai")
    await add(sqlite_db, _grant(1, "dot"), *_card("c"))
    assert list(await _routes(sqlite_db)) == ["Sonnet", "Haiku"]
    assert await _taken(sqlite_db, haiku) is None and await _taken(sqlite_db, sonnet) == "c"
    assert [pm_model_fit.shortfall(model, COMPLEX) for model in (OPUS, FABLE, None, SONNET, HAIKU)] == [0, 0, 0, 1, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("ticket_state", [None, "accepted", "missing"])
async def test_return_after_pin_cleanup_uses_the_normal_pickup_gates(sqlite_db, ticket_state):
    haiku = await _live(sqlite_db, "Haiku", HAIKU)
    sonnet = await _live(sqlite_db, "Sonnet", SONNET, provider="openai")
    server = await _live(sqlite_db, "Server", OPUS, principal="broker-claude")
    parked = await register_instance(principal="dot", label="Parked", session="Parked")
    now = utc_naive_now()
    card, brief = _card("c", waiting_until=now + timedelta(hours=1), waiting_reason="Проверка")
    card.responsible = "Parked"
    brief.body = {**brief.body, "state": "ready", "project": card.project,
                  "responsible": "Parked", "executor_principal": "dot"}
    if ticket_state:
        brief.body = {**brief.body, "stage": ISSUED, "title": "Пульт", "goal": "Добавить поле"}
        await add(sqlite_db, Item(kind="inbox", id="config", body={"enabled": True, "fast_dispatch": True}),
                  Item(kind="inbox", id="recovery", body={"since": stamp(now - timedelta(days=1))}))
    await add(sqlite_db, _grant(1, "dot"), card, brief)
    async with sqlite_db() as db:
        (await db.get(Instance, parked["instance_id"])).last_seen_at = now - timedelta(days=3)
        event = await record_event(db, room=card.room, task_id=card.task_id, kind="created")
        key = str(event.id)
        if ticket_state == "accepted":
            db.add(Item(kind=DELIVERY, id=key, body={
                "id": key, "room": card.room, "task": card.task_id, "state": "accepted",
                "at": stamp(now - timedelta(hours=1)), "target": "Parked", "attempt": 3,
            }))

    assert await replace_absent(now) == ["c"]
    assert await _taken(sqlite_db, sonnet) is None
    async with sqlite_db() as db:
        ticket = await db.get(Item, (DELIVERY, key))
        if ticket_state == "accepted":
            assert ticket.body["state"] == "accepted" and "due" not in ticket.body
        row = await db.get(Task, ("main", "c"))
        row.waiting_until = now - timedelta(seconds=1)
        label = (await attention_map(db, [row], now))["main", "c"]
        assert await recover(db, row, label, now)
        expected = PM_WAITING_ASSIGNEE if ticket_state else None
        assert (row.status, row.responsible, row.lease_holder) == ("open", expected, None)
    if ticket_state:
        assert await _taken(sqlite_db, sonnet) is None
        assert await recheck_delivery("main", "c", dispatch=True)
        async with sqlite_db() as db:
            ticket = await db.get(Item, (DELIVERY, key))
            row = await db.get(Task, ("main", "c"))
            assert row.responsible == "Sonnet" and ticket.body["state"] == "sent"
    assert await _taken(sqlite_db, server, "broker-claude") is None
    assert await _taken(sqlite_db, haiku) is None
    assert await _taken(sqlite_db, sonnet) == "c"


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [None, SOL])
async def test_dot_takes_a_personal_card_with_or_without_a_declared_model(sqlite_db, model):
    dot = await _live(sqlite_db, "DOT", model)
    other = await _live(sqlite_db, "Strong", None, provider="openai")
    card, brief = _card("own", personal=True)
    card.project = "personal"
    await add(sqlite_db, _grant(1, "dot"), card, brief)
    async with sqlite_db() as db:
        task, now = await db.get(Task, ("main", "own")), utc_naive_now()
        assert list(await selection.pm_routes(db, now, "personal", "x", private=True, skip_task="own")) == ["DOT"]
        idents = tuple(who[0].split("~")[0] for who in (other, dot))
        assert await pm_executor_selection.eligible(db, task, now, idents) == idents[1:]
    assert await _taken(sqlite_db, other) is None and await _taken(sqlite_db, dot) == "own"


def test_the_reason_names_the_model_and_not_the_session():
    route = selection._Route("dot", OPUS, utc_naive_now() - timedelta(minutes=1), "Acer_Vera", True, 42.4, S)
    why = selection.route_reason(route)
    assert OPUS in why and "42%" in why and "резерв" in why and "общий пул" in why
    assert "acer" not in why.casefold()


@pytest.mark.asyncio
@pytest.mark.parametrize(("stage", "assigned", "word"), [
    (ISSUED, "Strong", "другому экземпляру"),
    (CHOOSING, PM_WAITING_ASSIGNEE, PM_WAITING_PICK)])
async def test_a_session_takes_the_card_it_names_whatever_pm_has_chosen(sqlite_db, stage, assigned, word):
    """The choice of PM is a hint. A live lease of another session is still a lock."""
    strong, weak = await _live(sqlite_db, "Strong", OPUS), await _live(sqlite_db, "Weak", SOL)
    card, brief = _card("named")
    card.responsible = assigned
    bound = {"executor_principal": "dot", "executor_instance": strong[0].split("~")[0],
             "executor_epoch": 1, "responsible": assigned} if assigned == "Strong" else {}
    brief.body = {**brief.body, "stage": stage, **bound}
    await add(sqlite_db, _grant(1, "dot"), card, brief)
    async with sqlite_db() as db:
        task, ident = await db.get(Task, ("main", "named")), LeaseIdentity(weak[0].split("~")[0], 1)
        assert word in await pm_lease_refusal.refusal(db, task, utc_naive_now(), "dot", "Weak", ident)

    async def claim(who):
        return await tasks.claim(room="main", task_id="named", agent="dot", lease_seconds=600,
                                 session=who[1], instance=who[0])

    assert (await claim(weak))["holder_session"] == "Weak"
    with pytest.raises(tasks.TaskBusy):
        await claim(strong)
