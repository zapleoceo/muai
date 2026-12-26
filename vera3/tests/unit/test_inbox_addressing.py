"""Two messages of a group in a row: the question belongs to the one that names the owner. All names are invented."""
import asyncio
import hashlib
import json

import pytest
import pytest_asyncio
from dashboard.console.inbox import addressing, doubts
from dashboard.console.studio_team import state as st
from server_dispatcher import live
from test_inbox_dispatch import add, event
from test_inbox_one_triage import said
from test_inbox_recovery import configure
from test_server_dispatcher_core import Clock, FakeQueue, ok_result, ports
from vera_shared.db.engine import get_session
from vera_shared.db.models_graph import EntityAliasRow, EntityRow
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_links import EntityNicknameRow
from vera_shared.inbox import policy
from vera_shared.inbox.clarification import KIND
from vera_shared.inbox.wake import TRIAGE
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
GROUP = {"chat_id": 5, "chat_type": "chat", "chat_kind": "group", "direction": "received", "author_role": "counterparty"}


@pytest_asyncio.fixture
async def owner(sqlite_db, monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "77")
    async with get_session() as db:
        db.add(EntityRow(id=3, type="person", name="Максим Пробный", attributes={"username": "Zeta_Owner"}))
        await db.flush()
        db.add(EntityAliasRow(entity_id=3, source="telegram", identifier="user:77"))
        db.add(EntityNicknameRow(entity_id=3, token="Капитан", scope_kind="global", status="active", source="owner"))
        await known(db)


async def known(db) -> None:
    """Other members as the ingestor keeps them: two people, a channel and a bot that once wrote nothing as people."""
    db.add_all([EntityRow(id=4, type="person", name="Каппа Гость", attributes={"username": "kappa_guest"}),
                EntityRow(id=5, type="person", name="Лямбда Гость", attributes={"username": "Lambda_Guest"}),
                EntityRow(id=6, type="channel", name="Орбита", attributes={"username": "orbit_daily"}),
                EntityRow(id=7, type="bot", name="Помощник", attributes={"username": "orbit_helper"})])
    await db.flush()
    db.add_all([EntityAliasRow(entity_id=4, source="telegram", identifier="user:501"),
                EntityAliasRow(entity_id=5, source="telegram", identifier="user:502"),
                EntityAliasRow(entity_id=6, source="telegram", identifier="chat:600"),
                EntityAliasRow(entity_id=7, source="telegram", identifier="user:700")])


def row(text, **over):
    meta = {**GROUP, **over.pop("meta", {})}
    return {"id": 1, "source": "telegram", "meta": meta, "status": "done", "importance": 20,
            "triage": {"needs_action": False, "topics": [], "signals": []},
            "content": f"Author: @omega_writer [counterparty]\nChat: Тест (chat)\nDirection: received\n---\n{text}", **over}


@pytest.mark.parametrize("text,over,to", [
    ("@zeta_owner, будешь завтра?", {}, "owner"), ("@Kappa_Guest, будешь завтра?", {}, "other"),
    ("@kappa_guest и @zeta_owner, будете?", {}, "owner"), ("Кто будет завтра?", {}, None),
    ("@kappa_guest, будешь?", {"meta": {"chat_kind": "private"}}, None),
    ("@kappa_guest, будешь?", {"meta": {"reply_to_msg_id": 4}}, None),
    ("@kappa_guest, будешь?", {"source": "slack"}, None),
    ("@kappa_guest @lambda_guest, будете?", {}, "other"), ("@ZETA_OWNER будешь?", {}, "owner"), ("@zeta_owner", {}, "owner"),
    # A name further in the text is not an address, the name of the owner in any form keeps the question.
    ("Макс, посмотри макет от @kappa_guest и скажи своё мнение", {}, None),
    ("Кто сможет прислать план на ivan@example.com?", {}, None), ("ivan@example.com, пришлёте план?", {}, None),
    ("Максим, ответь пожалуйста, вот наш инстаграм @cafe_example", {}, None), ("вот наш инстаграм @cafe_example", {}, None),
    ("@cafe_example - наш инстаграм, глянешь?", {}, None), ("@zeta_owner_old будешь?", {}, None),
    ("@kappa_guest и Макс, приезжайте завтра", {}, None), ("@kappa_guest и остальные, будете?", {}, None),
    ("@kappa_guest, Максу передай?", {}, None), ("@kappa_guest, а Максимка будет?", {}, None),
    ("@kappa_guest, Maksym будет?", {}, None), ("@kappa_guest, Пробного ждём?", {}, None),
    ("@everyone кто глянет макет", {}, None), ("@channel скиньте свои планы", {}, None),
    ("@here отпишитесь кто едет", {}, None), ("@all отпишитесь кто едет", {}, None), ("@все кто едет?", {}, None),
    ("@kappa_guest @everyone кто едет?", {}, None), ("@kappa_guest спасибо! Остальные, скиньте планы", {}, None),
    ("@kappa_guest, вы с хозяином едете", {}, None), ("@kappa_guest, все едут?", {}, None),
    ("@kappa_guest, скажи всем", {}, None), ("@kappa_guest привет. Ребята, кто едет?", {}, None),
    ("@kappa_guest и @lambda_guest, коллеги, едете?", {}, None),
    ("@kappa_guest, спроси Капитан будет?", {}, None), ("@kappa_guest, а @zeta_owner будет?", {}, None),
    ("Макс, будешь завтра?", {}, None), ("Бот @some_helper_bot упал, Макс почини", {}, None),
    ("Макс, @kappa_guest спрашивает, приедешь ли ты", {}, None), ("zeta_owner, будешь?", {}, None),
    ("https://example.com/@author_x/post Макс, глянь", {}, None), ("https://example.com/@author_x/post глянь?", {}, None),
    # Called by the username: only a comma or a colon right after it. Verbs and pronouns are not guessed.
    ("@kappa_guest: будешь завтра?", {}, "other"), ("@kappa_guest посмотри макет", {}, None),
    ("@kappa_guest сможешь завтра?", {}, None), ("@kappa_guest а ты будешь?", {}, None),
    ("@kappa_guest , будешь?", {}, None), ("@kappa_guest, который чинил крышу, просит оплату. Переведёшь?", {}, None),
    ("@kappa_guest: «буду в пять». Встретишь его?", {}, None),
    ("@LAMBDA_GUEST, будешь?", {}, "other")])
async def test_the_name_in_the_text_decides(owner, text, over, to):
    assert await addressing.addressee(row(text, **over)) == to


# Review of PR 1060: requests to the owner himself. The model asks the owner, and the question has to stay.
TO_OWNER = [
    # The username opens the message, but it is told about, the owner is asked.
    "@kappa_guest сказал, что ключи у тебя. Где они лежат?",
    "@kappa_guest не отвечает. Сможешь забрать ключи вместо него?",
    # A channel or a bot is never the addressee.
    "@durov_channel посмотри последний пост, согласен?", "@helper_vera_bot не запускается, посмотришь?",
    "@orbit_daily, посмотри последний пост, согласен?", "@orbit_helper, посмотришь, почему молчит?",
    # A username unknown to the graph may be a second name of the owner.
    "@max_second_nick, пришлёшь фото?", "@kappa_guest и @max_second_nick, будете?",
    # Money, terms or access when the addressee is unclear.
    "@max_second_nick, пришли счёт за аренду?", "@kappa_guest сказал, что пароль у тебя, пришлёшь?"]


@pytest.mark.parametrize("text", TO_OWNER)
async def test_a_request_to_the_owner_keeps_its_question(owner, text):
    item = row(text, triage={"needs_action": True, "topics": [], "signals": [{"type": "question"}]}, importance=40)
    assert await addressing.addressee(item) is None
    for reaction in addressing.ASKS:
        asked = said(reaction)
        assert await addressing.apply(asked, item) is asked


# Review 3 of PR 1060: a username without a comma or a colon, or a story about the person: the question stays.
STORIES = [
    "@kappa_guest деньги перевёл, проверишь?", "@kappa_guest ключи у тебя оставил, посмотришь?",
    "@kappa_guest теперь в отпуске, сможешь забрать ключи вместо него?", "@kappa_guest очень ждёт ответа, напишешь ему?",
    "@kappa_guest здесь, ты скоро подъедешь?", "@kappa_guest или ты поедешь за ключами?",
    "@kappa_guest если не приедет, сможешь встретить гостей?", "@kappa_guest день рождения завтра, придёшь?",
    "@kappa_guest вещи забрал, закроешь дом?", "@kappa_guest, который чинил крышу, просит оплату. Переведёшь?",
    "@kappa_guest: «буду в пять». Встретишь его?",
    "@kappa_guest,который чинил крышу, просит оплату. Переведёшь?",
    "@kappa_guest,   который чинил крышу, просит оплату. Переведёшь?",
    "@kappa_guest,\nкоторый чинил крышу, просит оплату. Переведёшь?",
    "@kappa_guest:«буду в пять». Встретишь его?", "@kappa_guest:  «буду в пять». Встретишь его?",
    "@kappa_guest:\n«буду в пять». Встретишь его?", '@kappa_guest: "буду в пять". Встретишь его?',
    "@kappa_guest: ‘буду в пять’. Встретишь его?"]


@pytest.mark.parametrize("text", STORIES)
async def test_a_story_about_the_username_keeps_the_question(owner, text):
    item = row(text, triage={"needs_action": True, "topics": [], "signals": [{"type": "question"}]}, importance=40)
    assert await addressing.addressee(item) is None
    for reaction in addressing.ASKS:
        asked = said(reaction)
        assert await addressing.apply(asked, item) is asked


@pytest.mark.parametrize("text", [
    "Нужен доступ к серверу до пятницы", "Переведи аренду до пятницы", "Скинь 500 тысяч", "Скинь 500к за дом",
    "Дедлайн завтра, успеешь?", "Заплати за аренду", "Оплати счёт", "Верни долг", "Кинь на карту",
    "На карту пришли?", "Это за счёт ресторана?", "Нужно 2 млн", "Пришли 50 баксов", "Нужно 50 долларов",
    "Нужно 50 донгов", "Нужно 50 рублей", "500 k", "500 тыс", "2млн", "Pay the invoice", "Where is the money?",
    "Send me 100", "Пришли до 18:00", "Нужно к 09:30", "К пятнице сделаешь?", "До среды сможешь?",
    "До вечера", "К утру", "До обеда", "К завтра", "До 15.01", "К 26 декабря", "Until Friday", "By Monday",
    "By 5 pm", "Deadline tomorrow", "Need access", "Send login", "Password please", "Какой логин?",
    "Какой пароль?", "Пришли ключ от сервера"])
async def test_a_reply_with_money_a_term_or_access_keeps_the_question(owner, sqlite_db, text):
    from test_inbox_mention_other import TALK, replying  # noqa: PLC0415
    await replying(sqlite_db, {"sender_id": "501", "author_role": "counterparty"})
    item = row(text, meta={**TALK, "reply_to_msg_id": 10},
               triage={"needs_action": True, "topics": [], "signals": [{"type": "question"}]}, importance=40)
    asked = said()
    assert await addressing.apply(asked, item) is asked


@pytest.mark.parametrize("text", ["Ты придёшь на ужин?", "Как прошла встреча?", "Подойди к столу",
                                  "Будешь завтра?", "Come by the table", "See you Friday"])
async def test_an_ordinary_reply_to_another_person_is_not_for_owner(owner, sqlite_db, text):
    from test_inbox_mention_other import TALK, replying  # noqa: PLC0415
    await replying(sqlite_db, {"sender_id": "501", "author_role": "counterparty"})
    item = row(text, meta={**TALK, "reply_to_msg_id": 10},
               triage={"needs_action": True, "topics": [], "signals": [{"type": "question"}]}, importance=40)
    result = await addressing.apply(said(), item)
    assert result["route"] == "memory" and not result["review"] and result["outcome"] == addressing.TO_OTHER


@pytest.mark.parametrize("text", ["Заплати за аренду", "До 18:00 пришлёшь?", "Пришли логин", "Send me 100"])
async def test_an_explicit_other_recipient_takes_precedence_over_important_reply(owner, sqlite_db, text):
    from test_inbox_mention_other import TALK, replying  # noqa: PLC0415
    await replying(sqlite_db, {"sender_id": "501", "author_role": "counterparty"})
    item = row(f"@kappa_guest, {text}", meta={**TALK, "reply_to_msg_id": 10},
               triage={"needs_action": True, "topics": [], "signals": [{"type": "question"}]}, importance=40)
    result = await addressing.apply(said(), item)
    assert result["route"] == "memory" and not result["review"] and result["outcome"] == addressing.TO_OTHER


@pytest.mark.parametrize("text", [
    "@kappa_guest, переведи аренду", "@kappa_guest, пришли счёт за аренду?", "@kappa_guest, пришли пароль от wifi",
    "@kappa_guest, договор до 15.01 подпишешь?"])
async def test_money_terms_and_access_called_to_a_known_person_need_no_question(owner, text):
    result = await addressing.apply(said(), row(text, triage={"needs_action": True, "topics": ["финансы"], "signals": []},
                                                 importance=40))
    assert result["route"] == "memory" and not result["review"] and result["outcome"] == addressing.TO_OTHER


async def test_a_second_account_of_the_owner_is_known_by_his_own_messages(owner):
    async with get_session() as db:
        db.add(event(9, meta={**GROUP, "direction": "sent", "author_role": "self", "sender_username": "Zeta_Second",
                                     "sender_id": "78"}))
        db.add(EntityAliasRow(entity_id=3, source="telegram", identifier="user:78"))
    assert await addressing.addressee(row("@zeta_second, будешь завтра?")) == "owner"


    assert await addressing.addressee(row("@kappa_guest, а @zeta_second будет?")) is None  # a former username


@pytest.mark.parametrize("value", [None, "", "0", "78"])
async def test_without_the_name_of_the_owner_nothing_changes(owner, monkeypatch, value):
    monkeypatch.delenv("OWNER_TELEGRAM_ID") if value is None else monkeypatch.setenv("OWNER_TELEGRAM_ID", value)
    result = said()
    assert await addressing.apply(result, row("@kappa_guest, будешь завтра?")) is result


@pytest.mark.parametrize("reaction", ["needs_owner", "reply_needed"])
async def test_a_question_to_another_member_is_not_the_owners(owner, reaction):
    result = await addressing.apply(said(reaction, own=True), row("@kappa_guest, будешь завтра?"))
    assert result["route"] == "memory" and not result["review"] and not result["question"] and not result["own"]
    assert result["_dispatcher"]["reaction"] == "no_action" and result["outcome"] == "обращение к другому"


async def test_a_question_to_the_owner_is_not_closed_silently(owner):
    calm = {**said("no_action"), "low_confidence": True}
    result = await addressing.apply(calm, row("@zeta_owner, будешь завтра?"))
    assert result["review"] and result["_dispatcher"]["reaction"] == "needs_owner" and "low_confidence" not in result
    thanks = said("no_action")
    assert await addressing.apply(thanks, row("@zeta_owner, спасибо")) is thanks
    task, answered = said("assign", route="ops"), row("@kappa_guest, будешь?", owner_answer="да")
    assert await addressing.apply(task, row("@kappa_guest, подготовь отчёт")) is task
    asked = said()
    assert await addressing.apply(asked, answered) is asked
    waiting = doubts.wait_triage(asked)
    assert await addressing.apply(waiting, row("@zeta_owner, будешь?")) is waiting


@pytest.mark.parametrize("number,to", [(b"77", "other"), (b"99", None), (None, None)])
async def test_an_account_unknown_to_the_graph_may_be_the_one_addressed(owner, number, to):
    identity = {"identity": hashlib.sha256(number).hexdigest()} if number else {}
    await st.put("telegram_account", "1", {"id": "primary", "name": "Основной", **identity})
    assert await addressing.addressee(row("@kappa_guest, будешь?")) == to


async def test_a_slow_read_is_a_doubt(owner, monkeypatch):
    async def slow(_ids, _named):
        await asyncio.sleep(5)

    monkeypatch.setattr(addressing, "READ_S", 0.05)
    monkeypatch.setattr(addressing, "_own_messages", slow)
    assert await addressing.addressee(row("@kappa_guest, будешь?")) is None


@pytest.mark.parametrize("status", ["pending", "processing"])
async def test_the_first_triage_is_awaited_and_then_the_model_is_right(owner, status):
    asked, item = said(), row("@kappa_guest, будешь завтра?", status=status, triage={})
    result = await addressing.apply(asked, item, waits=1)
    assert (result["route"], result["reaction"], result["triage_waits"]) == ("fallback", TRIAGE, 2)
    assert await addressing.apply(asked, item, waits=doubts.TRIAGE_WAITS) is asked


@pytest.mark.parametrize("over", [
    {"triage": {}}, {"importance": 70}, {"status": "error"}, {"nature": "my_intent"},
    {"triage": {"needs_action": True, "signals": [{"type": "anomaly"}]}}])
async def test_what_matters_stays_with_the_model(owner, over):
    asked = said()
    assert await addressing.apply(asked, row("@kappa_guest, будешь завтра?", **over)) is asked


async def test_a_threat_a_doubt_and_unclear_money_are_not_closed_by_the_name(owner):
    other = row("@kappa_guest, будешь завтра?")
    for kept, item in ((said("security_alert"), other), (said(by="rule:low_confidence"), other),
                       (said(), row("@mu_stranger, пришли счёт и оплату?"))):
        assert await addressing.apply(kept, item) is kept


async def test_two_messages_in_a_row_give_one_question_from_the_right_one(owner, sqlite_db):
    """The model is asked about each message apart and here gives both the same answer about the owner."""
    await configure()
    texts = {1: "@zeta_owner, ты с нами завтра?", 2: "@kappa_guest, а ты с нами завтра?"}
    await add(sqlite_db, *(event(n, meta=GROUP) for n in texts),
              *(InboxItemRow(source_kind="event", source_ref=str(n), source="telegram", status="new", summary=text)
                for n, text in texts.items()))
    found = {}
    for n, text in texts.items():
        verdict = ok_result(json.dumps({"reaction": "needs_owner", "question": "Участвуете завтра?", "confidence": 0.9}))
        choice = policy.ProjectChoice("personal", "verified", None, [])
        found[n], _ = await live.decide_row(ports(FakeQueue(verdict), Clock(utc_naive_now())), {"fence": "f"},
                                            {**row(text), "id": n, "_project_choice": choice}, 5)
    assert found[1]["review"] and found[1]["question"] and not found[2]["review"]
    assert found[2]["route"] == "memory" and not await st.find(KIND, "2")
