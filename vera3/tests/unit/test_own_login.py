"""The owner's own login from his device is not an alarm. Everything uncertain still is. All values are made up."""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_alarms
from bot_telegram.owner_mail_worker import deliver_due
from console_kit import client, console_app, console_token
from dashboard.console import session
from dashboard.console.inbox import own_login_past
from dashboard.console.studio_team import state as st
from ingestor_gmail.message_parse import _format_event
from sqlalchemy import update
from sqlalchemy.exc import OperationalError
from test_inbox_dispatch import add, event
from test_inbox_one_triage import card, one, said  # noqa: F401
from test_inbox_recovery import configure, lease
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_inbox import InboxItemRow, OwnerActionRow
from vera_shared.inbox import alarm
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import owner_actions as oa
from vera_shared.inbox.runtime_rapid import known_browsers, own_login, rapid
from vera_shared.timeutil import utc_naive_now

os.environ.setdefault("GMAIL_CLIENT_ID", "test")
os.environ.setdefault("GMAIL_CLIENT_SECRET", "test")
from ingestor_gmail import sender_backfill  # noqa: E402

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("sqlite_db")]
HOME, OTHER = "203.0.113.7", "198.51.100.9"
MAIL = "owner@example.test"
LAPTOP = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/150.0.0.0 Safari/537.36"
LINUX = LAPTOP.replace("Windows NT 10.0; Win64; x64", "X11; Linux x86_64")
PHONE = LAPTOP.replace("Windows NT 10.0; Win64; x64", "Linux; Android 10; K").replace("Safari", "Mobile Safari")
API = "/console/api/prefs"
INSTAGRAM = {"sender": "mail.instagram.com", "subject": "New login to Instagram from Chrome on Windows"}
CITY = {"device": "windows-chrome", "place": "old town, land"}


@pytest.fixture(autouse=True)
def fresh_process(monkeypatch):
    monkeypatch.setattr(known_browsers, "_written", {})


def letter(login: datetime, *, ip=HOME, browser=LAPTOP, email=MAIL) -> str:
    return ("From: Cloudflare\nSubject: x\n---\nYour account was accessed from a new IP address near Town\r\n\r\n"
            "If you recognize this activity, no further action is required.\r\n\r\nAccess details\r\n"
            f"- Email: {email}\r\n- Time: {login:%Y-%m-%d %H:%M:%S} UTC\r\n- IP address: {ip}\r\n"
            f"- Browser: {browser}\r\n\r\nNot you?\r\nImmediately change your password and enable two-factor "
            "authentication.\r\n")


async def visit(ip=HOME, browser=LAPTOP, *, cookie: str | None = None) -> int:
    async with client(console_app(), signed_in=False) as c:
        c.cookies.set(session.CONSOLE_COOKIE, console_token() if cookie is None else cookie)
        return (await c.get(API, headers={"CF-Connecting-IP": ip, "User-Agent": browser})).status_code


async def seen_at(at: datetime) -> None:
    await known_browsers._save(known_browsers.pair_id(HOME, "windows-chrome"), at)


async def decide(db, *, ago=timedelta(seconds=10), subject="[Alert] New login from a different IP address", sender="notify.cloudflare.com", **fields):
    text = fields.pop("text", None)
    login = utc_naive_now() - ago
    await configure()
    row = event(1, source="gmail", account=MAIL, received_at=utc_naive_now(), at=login, meta={
        "direction": "received", "subject": subject, "from": "Cloudflare <noreply@notify.cloudflare.com>",
        **({"sender_verified": sender} if sender else {})})
    row.content_text = text or letter(login, **fields)
    await add(db, row)
    agent = AsyncMock(return_value=said("security_alert", route="ops"))
    await rapid.process_event(await lease(1), agent=agent)
    return await st.find(repo.RECEIPT, "1"), agent


async def assert_alarm(receipt) -> None:
    assert receipt["handover"] == "alarm" and await card() is not None
    assert (await st.find(alarm.KIND, "1"))["state"] == "pending"


async def test_own_login_is_kept_with_its_reason_and_without_an_alarm(sqlite_db, one):  # noqa: F811
    assert await visit() == 200
    receipt, agent = await decide(sqlite_db)
    assert receipt["decision"] == "memory" and not receipt["task_id"]
    assert re.fullmatch(r"Ваш вход в Cloudflare с ноутбука в \d\d:\d\d\. Chrome на Windows, "
                        r"адрес и устройство те же, что у Пульта", receipt["reason"])
    assert await card() is None and not await st.find(alarm.KIND, "1")
    agent.assert_not_awaited()


@pytest.mark.parametrize("change", [
    {"ip": OTHER},
    {"browser": LINUX},
    {"browser": LAPTOP + " OPR/140.0"},
    {"browser": "curl/8"},
    {"email": "other@example.test"},
    {"sender": None},
    {"sender": "cloudflare.example.test"},
    {"subject": "[Alert] Your password was changed"},
    {"subject": "[Alert] Two-factor authentication disabled"},
    {"subject": "[Alert] API token created"},
    {"subject": "[Alert] Your account email was changed"},
    {"ago": timedelta(hours=1, minutes=5)},
    {"ago": timedelta(minutes=-5)},
])
async def test_anything_else_is_an_alarm(sqlite_db, one, change):  # noqa: F811
    await visit()
    receipt, _ = await decide(sqlite_db, **change)
    await assert_alarm(receipt)


@pytest.mark.parametrize("pult,browser,name", [
    (LAPTOP, LAPTOP.replace("150", "149"), "с ноутбука"),  # an update between the two visits
    (PHONE, PHONE, "с телефона"),
    (LINUX, LINUX, "Chrome на Linux"),  # the phone in desktop mode
])
async def test_every_device_of_the_pult_is_known(sqlite_db, one, pult, browser, name):  # noqa: F811
    await visit(browser=pult)
    receipt, _ = await decide(sqlite_db, browser=browser)
    assert receipt["decision"] == "memory" and name in receipt["reason"]


async def test_no_data_is_an_alarm(sqlite_db, one):  # noqa: F811
    receipt, _ = await decide(sqlite_db)
    await assert_alarm(receipt)


async def test_old_visit_is_an_alarm(sqlite_db, one):  # noqa: F811
    await seen_at(utc_naive_now() - own_login.WINDOW - timedelta(minutes=1))
    receipt, _ = await decide(sqlite_db)
    await assert_alarm(receipt)


def city_letter(place="Old Town, Land", device="Windows · Chrome") -> str:
    return (f"From: x\n---\nWe noticed a login from a device you don&#039;t usually use. {device} · {place} "
            "December 1 at 2:15 AM (PDT) If this was you, fine.")


async def confirm(params, *, system="instagram", by="owner", ago=timedelta(days=1), event_id=900):
    assert await oa.learn_login(event_id, system=system, account=MAIL, params=params, at=utc_naive_now() - ago)
    async with get_session() as db:
        await db.execute(update(OwnerActionRow).values(recorded_by=by))


async def test_letter_without_an_address_needs_a_confirmation(sqlite_db, one):  # noqa: F811
    await visit()
    receipt, _ = await decide(sqlite_db, **INSTAGRAM, text=city_letter())
    await assert_alarm(receipt)


async def test_confirmed_device_and_place_are_quiet(sqlite_db, one):  # noqa: F811
    await confirm(CITY)
    receipt, _ = await decide(sqlite_db, **INSTAGRAM, text=city_letter())
    assert receipt["decision"] == "memory" and "вы уже подтверждали это устройство" in receipt["reason"]


@pytest.mark.parametrize("confirmed,text", [
    ({"by": "pult-mcp"}, city_letter()),  # an agent pressed the button, not Dmitry
    ({"system": "threads"}, city_letter()),
    ({}, city_letter(place="Far City, Land")),
    ({}, city_letter(device="Linux · Chrome")),
])
async def test_confirmation_covers_only_the_same_login(sqlite_db, one, confirmed, text):  # noqa: F811
    await confirm(CITY, **confirmed)
    receipt, _ = await decide(sqlite_db, **INSTAGRAM, text=text)
    await assert_alarm(receipt)


@pytest.mark.parametrize("days,quiet", [(29, True), (31, False)])
async def test_confirmed_address_expires(sqlite_db, one, days, quiet):  # noqa: F811
    await confirm({"device": "windows-chrome", "ip": HOME}, system="cloudflare", ago=timedelta(days=days))
    receipt, _ = await decide(sqlite_db)
    assert (receipt["decision"] == "memory") is quiet


def reply(text, *, user=5, to=77, bot=9):
    return SimpleNamespace(text=text, from_user=SimpleNamespace(id=user), chat=SimpleNamespace(id=5),
                           reply_to_message=SimpleNamespace(message_id=to, from_user=SimpleNamespace(id=bot)),
                           reply=AsyncMock())


async def alarmed(db):
    receipt, _ = await decide(db, **INSTAGRAM, text=city_letter())
    assert receipt["security"]["params"] == CITY
    async with db() as s:  # PostgreSQL does this with the trigger of migration 092
        s.add(InboxItemRow(source_kind="event", source_ref="1", status="decided", kind="security",
                           reaction="security_alert", received_at=utc_naive_now(), steps=[], kv_receipt=receipt))
    send = AsyncMock(return_value=77)
    assert await office_alarms.post_alarm() and await deliver_due(send, utc_naive_now()) == 1
    assert office_alarms.ASK in send.await_args.args[1]


async def test_reply_it_was_me_is_remembered(sqlite_db, one):  # noqa: F811
    await alarmed(sqlite_db)
    message = reply("Да, это я!")
    assert await office_alarms.handle_reply(message, 5, 9)
    assert "Запомнил" in message.reply.await_args.args[0]
    assert await oa.confirmed_login("instagram", MAIL, CITY, utc_naive_now())


@pytest.mark.parametrize("message", [
    reply("это не я"), reply("это я?"), reply("кто это"), reply("это я", user=6), reply("это я", to=78),
    reply("это я", bot=8),
])
async def test_other_replies_teach_nothing(sqlite_db, one, message):  # noqa: F811
    await alarmed(sqlite_db)
    assert not await office_alarms.handle_reply(message, 5, 9)
    assert not await oa.confirmed_login("instagram", MAIL, CITY, utc_naive_now())


@pytest.mark.parametrize("text", ["это я", "Да, это был я", "мой вход", "это моё устройство", "мой телефон",
                                  "я заходил с ноутбука"])
async def test_plain_words_of_the_owner(text):
    assert office_alarms._MINE.fullmatch(text.casefold().replace("ё", "е"))


@pytest.mark.parametrize("domain,subject,body,params", [
    ("vercel.com", "New sign-in detected on your Vercel account",
     f"Your Vercel account {MAIL} was recently signed-in from a new location: Location: Town Time: now "
     f"Browser: Mobile Chrome 150.0.0.0 on Android 10 IP: {HOME} Don't", {"device": "android-chrome", "ip": HOME}),
    ("openrouter.ai", "Unrecognized device signed in to your OpenRouter account",
     f"Device type: X11 Opera for Linux Location: Town, Land ({HOME}) Time: now",
     {"device": "linux-opera", "ip": HOME}),
    ("auth.opera.com", "Выполнен вход в вашу учетную запись Opera",
     f"Браузер: Opera 140.0.0 OS: Windows 10 IP: {HOME} Местонахождение: Town", {"device": "windows-opera", "ip": HOME}),
    ("x.ai", "New login to your Grok Account",
     f"IP address: {HOME} Location: Town Browser: GrokAppAndroid/1 (samsung) If you notice",
     {"device": "android-app", "ip": HOME}),
    ("link.com", "New login from Linux (Opera)", "- Device: Linux (Opera) - Location: Town, Land - When: May 1",
     {"device": "linux-opera", "place": "town, land"}),
    ("link.com", "Новый вход с Android (Opera Mobile)",
     "действий не требуется. Android (Opera Mobile) Town, Land 6 ноября 2026 г.",
     {"device": "android-opera", "place": "town, land"}),
    ("tm.openai.com", "New sign-in to your OpenAI account",
     "Approximate location : Town, LD Device : Chrome on Windows If this was you",
     {"device": "windows-chrome", "place": "town, ld"}),
    ("tm.openai.com", "Your OpenAI password was changed",
     "Approximate location : Town, LD Device : Chrome on Windows If this was you", None),
    ("accounts.google.com", "Security alert", "New sign-in on Windows", None),
])
async def test_formats_of_the_services(domain, subject, body, params):
    found = own_login.parse(domain, {"account": MAIL, "meta": {"subject": subject}, "content": "x\n---\n" + body})
    assert (found.params if found else None) == params


async def test_reply_after_an_agent_closed_the_alarm_is_remembered(sqlite_db, one):  # noqa: F811
    await alarmed(sqlite_db)
    await oa.mark_expected("1", recorded_by="pult-mcp")
    assert not await oa.confirmed_login("instagram", MAIL, CITY, utc_naive_now())
    message = reply("это я")
    assert await office_alarms.handle_reply(message, 5, 9)
    assert "Запомнил" in message.reply.await_args.args[0]
    assert await oa.confirmed_login("instagram", MAIL, CITY, utc_naive_now())
    await oa.mark_expected("1", recorded_by="pult-mcp")  # a later press by the agent takes nothing back
    assert await oa.confirmed_login("instagram", MAIL, CITY, utc_naive_now())


@pytest.mark.parametrize("change", ["forgotten", "closed"])
async def test_reply_does_not_claim_what_was_not_remembered(sqlite_db, one, change):  # noqa: F811
    await alarmed(sqlite_db)
    async with get_session() as db:
        if change == "closed":
            await db.execute(update(InboxItemRow).values(reaction="no_action"))
    if change == "forgotten":
        await oa.mark_expected("1", recorded_by="owner")
        async with get_session() as db:
            await db.execute(update(OwnerActionRow).values(confirmed=False))
    message = reply("это я")
    assert await office_alarms.handle_reply(message, 5, 9)
    assert "Запомнил" not in message.reply.await_args.args[0]
    assert not await oa.confirmed_login("instagram", MAIL, CITY, utc_naive_now())


async def test_senders_are_the_same_in_both_services():
    assert {domain: letter.system for domain, letter in own_login.LETTERS.items()} == oa.LOGIN_SENDERS


@pytest.mark.parametrize("results,write,stored", [
    ("mx.google.com; dkim=pass header.i=@mail.instagram.com header.s=s header.b=abc; "
     "dmarc=pass (p=REJECT) header.from=mail.instagram.com", True, "mail.instagram.com"),
    ("mx.google.com; dkim=pass header.i=@mail.instagram.com header.s=s header.b=abc; "
     "dmarc=pass (p=REJECT) header.from=mail.instagram.com", False, None),
    ("mx.google.com; dkim=pass header.i=@evil.test header.s=s header.b=abc; "
     "dmarc=fail (p=REJECT) header.from=mail.instagram.com", True, None),
])
async def test_past_letter_gets_the_same_sender_check(sqlite_db, monkeypatch, results, write, stored):
    now, sender = utc_naive_now(), "Instagram <security@mail.instagram.com>"
    row = event(1, source="gmail", account=MAIL, received_at=now - timedelta(days=9), at=now, meta={
        "direction": "received", "subject": INSTAGRAM["subject"], "from": sender})
    row.source_event_id = "m1"
    row.content_text = city_letter()
    await add(sqlite_db, row)
    monkeypatch.setattr(sender_backfill.MessageFetcher, "token", AsyncMock(return_value="t"))
    monkeypatch.setattr(sender_backfill, "fetch_headers", AsyncMock(return_value={"payload": {"headers": [
        {"name": "From", "value": sender}, {"name": "Authentication-Results", "value": results}]}}))
    assert sum((await sender_backfill.verify(now, write=write)).values()) == 1
    async with get_session() as db:
        assert (await db.get(EventRow, 1)).metadata_.get("sender_verified") == stored
    assert bool(await own_login_past.learn(now, write=True)) is bool(stored)


async def test_past_letters_are_learned_once_and_only_from_his_devices(sqlite_db):
    now = utc_naive_now()

    def past(n, device, at, sender="mail.instagram.com"):
        row = event(n, source="gmail", account=MAIL, received_at=at, at=at, meta={
            "direction": "received", "subject": INSTAGRAM["subject"], "from": "Instagram <security@mail.instagram.com>",
            **({"sender_verified": sender} if sender else {})})
        row.content_text = city_letter(device=device)
        return row

    await add(sqlite_db, past(1, "Windows · Chrome", now - timedelta(days=90)),
              past(2, "Apple iPhone · Instagram", now - timedelta(days=9)), past(3, "Windows · Opera", now),
              past(4, "Linux · Chrome", now - timedelta(days=9)),
              past(5, "Windows · Edge", now - timedelta(days=9), sender=None))
    before = now - timedelta(minutes=1)
    assert await own_login_past.learn(before, write=False) == {"instagram windows-chrome": 1}
    assert not await oa.confirmed_login("instagram", MAIL, CITY, now)
    assert await own_login_past.learn(before, write=True) == {"instagram windows-chrome": 1}
    assert not await own_login_past.learn(before, write=True)
    assert await oa.confirmed_login("instagram", MAIL, CITY, now)


async def test_only_a_verified_session_and_a_real_address_are_remembered(sqlite_db):
    assert await visit(cookie="forged") == 401
    for proxy in ("172.64.0.5", "2606:4700::5", "", "x"):
        assert await visit(ip=proxy) == 200
    assert not await st.rows(known_browsers.KIND)
    await visit()
    stored = await st.rows(known_browsers.KIND)
    assert len(stored) == 1 and HOME not in str(stored) and "Chrome" not in str(stored)


async def test_pult_works_when_the_visit_cannot_be_saved(sqlite_db, monkeypatch):
    monkeypatch.setattr(known_browsers, "_save", AsyncMock(side_effect=OperationalError("x", {}, OSError())))
    assert await visit() == 200


async def test_visits_are_written_rarely_and_old_ones_removed(sqlite_db, monkeypatch):
    await known_browsers._save("old", utc_naive_now() - known_browsers.KEEP - timedelta(minutes=1))
    await visit()
    assert not await st.find(known_browsers.KIND, "old")
    assert await st.find(known_browsers.KIND, known_browsers.pair_id(HOME, "windows-chrome"))
    save = AsyncMock()
    monkeypatch.setattr(known_browsers, "_save", save)
    await visit()
    save.assert_not_awaited()
    await visit(ip=OTHER)
    save.assert_awaited_once()


async def test_cloudflare_ranges_match_nginx():
    conf = Path(__file__).parents[2] / "infra/nginx/vera3-mcp-zones.conf"
    trusted = re.findall(r"^set_real_ip_from (\S+);", conf.read_text(encoding="utf-8"), re.M)
    assert sorted(map(str, known_browsers.CLOUDFLARE)) == sorted(trusted)


SIGNED = ("mx.google.com; dkim=pass header.i=@notify.cloudflare.com header.s=s header.b=abc; "
          "dkim=pass header.i=@relay.example.test header.s=s header.b=abc; "
          "spf=pass (google.com: domain of a@notify.cloudflare.com designates 192.0.2.1 as permitted sender) "
          "smtp.mailfrom=a@notify.cloudflare.com; "
          "dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=notify.cloudflare.com")


@pytest.mark.parametrize("results,sender,verified", [
    ((SIGNED,), "Cloudflare <noreply@notify.cloudflare.com>", "notify.cloudflare.com"),
    ((), "Cloudflare <noreply@notify.cloudflare.com>", None),
    ((SIGNED,), "Cloudflare <noreply@evil.test>", None),
    ((SIGNED.replace("dmarc=pass", "dmarc=fail"),), "Cloudflare <noreply@notify.cloudflare.com>", None),
    (("mx.google.com; spf=fail smtp.mailfrom=a@evil.test", SIGNED), "C <noreply@notify.cloudflare.com>", None),
    ((SIGNED,), "a@evil.test, noreply@notify.cloudflare.com", None),
])
async def test_ingestor_stores_only_a_sender_confirmed_by_gmail(results, sender, verified):
    headers = [{"name": "From", "value": sender}, {"name": "To", "value": MAIL},
               *({"name": "Authentication-Results", "value": value} for value in results)]
    made = _format_event(MAIL, {"id": "m1", "threadId": "t1", "payload": {"headers": headers}})
    assert made["metadata_"].get("sender_verified") == verified
