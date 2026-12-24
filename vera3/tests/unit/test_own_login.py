"""The owner's own login from the laptop is not an alarm. Everything uncertain still is. All values are made up."""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app, console_token
from dashboard.console import known_browsers, session
from dashboard.console.inbox import own_login, rapid, repo
from dashboard.console.studio_team import state as st
from ingestor_gmail.message_parse import _format_event
from sqlalchemy.exc import OperationalError
from test_inbox_dispatch import add, event
from test_inbox_one_triage import card, one, said  # noqa: F401
from test_inbox_recovery import configure, lease
from vera_shared.inbox import alarm
from vera_shared.timeutil import utc_naive_now

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("sqlite_db")]
HOME, OTHER = "203.0.113.7", "198.51.100.9"
MAIL = "owner@example.test"
LAPTOP = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/150.0.0.0 Safari/537.36"
LINUX = LAPTOP.replace("Windows NT 10.0; Win64; x64", "X11; Linux x86_64")
API = "/console/api/prefs"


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
    await known_browsers._save(known_browsers.pair_id(HOME, LAPTOP), at)


async def decide(db, *, ago=timedelta(seconds=10), subject=own_login.SUBJECT, sender=own_login.SENDER, **fields):
    login = utc_naive_now() - ago
    await configure()
    row = event(1, source="gmail", account=MAIL, received_at=utc_naive_now(), at=login, meta={
        "direction": "received", "subject": subject, "from": "Cloudflare <noreply@notify.cloudflare.com>",
        **({"sender_verified": sender} if sender else {})})
    row.content_text = letter(login, **fields)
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
    assert re.fullmatch(r"Ваш вход в Cloudflare с ноутбука в \d\d:\d\d\. Chrome 150 на Windows, "
                        r"адрес тот же, что у Пульта", receipt["reason"])
    assert await card() is None and not await st.find(alarm.KIND, "1")
    agent.assert_not_awaited()


@pytest.mark.parametrize("change", [
    {"ip": OTHER},
    {"browser": LINUX},
    {"browser": LAPTOP.replace("150", "149")},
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


async def test_same_foreign_system_in_the_pult_is_not_the_laptop(sqlite_db, one):  # noqa: F811
    await visit(browser=LINUX)
    receipt, _ = await decide(sqlite_db, browser=LINUX)
    await assert_alarm(receipt)


async def test_no_data_is_an_alarm(sqlite_db, one):  # noqa: F811
    receipt, _ = await decide(sqlite_db)
    await assert_alarm(receipt)


async def test_old_visit_is_an_alarm(sqlite_db, one):  # noqa: F811
    await seen_at(utc_naive_now() - own_login.WINDOW - timedelta(minutes=1))
    receipt, _ = await decide(sqlite_db)
    await assert_alarm(receipt)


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
    assert await st.find(known_browsers.KIND, known_browsers.pair_id(HOME, LAPTOP))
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
