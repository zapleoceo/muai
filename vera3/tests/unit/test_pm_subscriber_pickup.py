"""Live subscribers can take one PM task, under their own principal."""
import pytest
from test_inbox_dispatch import add
from test_pm_model_routing import ASTRA, COMPLEX, OPUS, _card, _grant, _live, _taken
from vera_shared.inbox.delivery import selection
from vera_shared.timeutil import utc_naive_now


@pytest.mark.asyncio
@pytest.mark.parametrize(("agent", "label", "model"), [("dot", "DOT", ASTRA), ("claude-duet", "Duet", OPUS)])
async def test_subscriber_pm_assignment(sqlite_db, agent, label, model):
    who = await _live(sqlite_db, label, model, principal=agent)
    await add(sqlite_db, _grant(1, agent), *_card("work"))
    async with sqlite_db() as db:
        routes = await selection.pm_routes(db, utc_naive_now(), "Vera", "Добавить поле", models=COMPLEX,
                                           skip_task="work", common_pool=True)
    assert label in routes
    assert await _taken(sqlite_db, who, agent) == "work"
