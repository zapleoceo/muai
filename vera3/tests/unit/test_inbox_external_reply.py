"""A reply to a message of another chat, without the owner in this one: memory only. All names are invented."""
import pytest
from test_inbox_addressing import GROUP, owner, row  # noqa: F401
from test_inbox_one_triage import said
from vera_shared.inbox import addressing
from vera_shared.inbox.wake import TRIAGE

pytestmark = pytest.mark.asyncio
DETACHED = {**GROUP, "external_reply": True, "owner_participates": False}


def external(text: str = "Да, в пять будет нормально?", **over):
    meta = {**DETACHED, **over.pop("meta", {})}
    return row(text, meta=meta, **over)


@pytest.mark.parametrize("reaction", ["needs_owner", "reply_needed"])
async def test_an_external_reply_without_the_owner_is_only_remembered(owner, reaction):  # noqa: F811
    result = await addressing.apply(said(reaction), external())
    assert result["route"] == "memory" and not result["review"] and not result["question"]
    assert result["outcome"] == addressing.DETACHED and result["_dispatcher"]["reaction"] == "no_action"


@pytest.mark.parametrize("over", [
    {"meta": {"owner_participates": True}},
    {"meta": {"owner_participates": None}},
    {"meta": {"chat_kind": "private"}},
    {"meta": {"external_reply": False, "reply_to_msg_id": 4}},
    {"triage": {"needs_action": True, "topics": [], "signals": []}},
    {"triage": {"needs_action": False, "topics": [], "signals": [{"type": "anomaly"}]}},
    {"importance": 70},
    {"nature": "my_intent"},
])
async def test_any_sign_of_the_owner_or_of_an_action_keeps_the_decision(owner, over):  # noqa: F811
    asked = said("reply_needed")
    assert await addressing.apply(asked, external(**over)) is asked


@pytest.mark.parametrize("text", [
    "@zeta_owner, посмотришь?", "Макс, посмотришь?", "Капитан, посмотришь?", "Ребята, кто посмотрит?",
    "@max_second_nick, посмотришь?", "Скинешь пароль от wifi?", "Переведи за аренду?"])
async def test_a_call_to_the_owner_money_or_access_keeps_the_decision(owner, text):  # noqa: F811
    asked = said("needs_owner")
    assert await addressing.apply(asked, external(text)) is asked


async def test_an_urgent_verdict_is_not_silenced(owner):  # noqa: F811
    asked = said("reply_needed")
    asked["_dispatcher"] = {**asked["_dispatcher"], "urgent": True}
    assert await addressing.apply(asked, external()) is asked


async def test_an_untriaged_external_reply_waits_for_the_first_triage(owner):  # noqa: F811
    result = await addressing.apply(said("reply_needed"), external(status="pending", triage=None))
    assert result["route"] == "fallback" and result["reaction"] == TRIAGE and result["triage_waits"] == 1
