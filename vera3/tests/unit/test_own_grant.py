"""Google's letter about access the owner gave to Vera himself is not an alarm. All addresses are made up."""
from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console.studio_team import state as st
from sqlalchemy import update
from sqlalchemy.exc import OperationalError
from test_inbox_dispatch import add, event
from test_inbox_one_triage import card, one, said  # noqa: F401
from test_inbox_recovery import configure, lease
from vera_shared.db.engine import get_session
from vera_shared.db.models_inbox import OwnerActionRow
from vera_shared.inbox import alarm, jobs, own_grants
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import owner_actions as oa
from vera_shared.inbox.runtime_rapid import own_grant, rapid
from vera_shared.timeutil import utc_naive_now

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("sqlite_db")]
BOX, SPARE, OTHER = "owner.box@example.test", "spare@example.test", "other@example.test"
SUBJECT = "Оповещение системы безопасности"
LONG_AGO = timedelta(seconds=40)  # past the grace, so the decision is final


def own_ru(app="veranda.my", email=BOX) -> str:
    return (f'[image: Google]\r\nУ приложения "{app}" есть доступ к некоторым данным вашего аккаунта\r\nGoogle\r\n\r\n\r\n'
            f"{email}\r\n\r\nЕсли вы не разрешали приложению \"{app}\" использовать данные, проверьте.")


def own_uk(app="veranda.my", email=BOX) -> str:
    return (f"[image: Google]\nВи надали додатку {app} доступ до деяких даних свого облікового запису\nGoogle\n\n\n"
            f"{email}\n\nЯкщо ви не надавали додатку {app} доступ, перевірте.")


def own_en(app="veranda.my", email=BOX) -> str:
    return f"[image: Google]\n{app} was granted access to your Google Account\n\n\n{email}\n\nIf you did not grant access"


def copy_ru(app="veranda.my", email=BOX) -> str:
    return (f"Это копия оповещения системы безопасности, отправленного для аккаунта\n{email}. Адрес {SPARE} указан "
            "для него в качестве\nрезервного. Если вы не узнаёте этот аккаунт, отмените связь\n"
            f"<https://accounts.google.com/AccountDisavow?adt=x&rfn=127>\nс ним.\n[image: Google]\nТеперь у приложения {app} "
            f"есть доступ к Вашему связанному\nаккаунту Google\n\n\n{email}\n\nЕсли Вы не предоставляли доступ")


def copy_uk(app="veranda.my", email=BOX) -> str:
    return (f"Це копія сповіщення системи безпеки, яке ми надіслали на адресу\n{email}. {SPARE} – резервна адреса.\n"
            f"[image: Google]\n{app} тепер має доступ до Вашого зв’язаного облікового запису Google\n\n\n{email}\n\nЯкщо")


def copy_en(app="veranda.my", email=BOX) -> str:
    return (f"This is a copy of a security alert sent to {email}. {SPARE} is the recovery email.\n[image: Google]\n"
            f"{app} was granted access to your linked Google Account\n\n\n{email}\n\nIf you did not grant access")


async def connect(email=BOX, *, ago=timedelta(0), by=own_grants.BY_CONSENT) -> None:
    await own_grants.remember_grant(email, "gmail")
    async with get_session() as db:
        await db.execute(update(OwnerActionRow).values(at=utc_naive_now() - ago, recorded_by=by))


def mail(at: datetime, *, text=None, subject=SUBJECT, account=BOX, sender="accounts.google.com"):
    row = event(1, source="gmail", account=account, received_at=utc_naive_now(), at=at, meta={
        "direction": "received", "subject": subject, "from": "Google <no-reply@accounts.google.com>",
        **({"sender_verified": sender} if sender else {})})
    row.content_text = "Author: Google\nSubject: x\n---\n" + (text or own_ru())
    return row


async def look(**ticket):
    agent = AsyncMock(return_value=said("security_alert", route="ops"))
    await rapid.process_event(await lease(1, **ticket), agent=agent)
    return await st.find(repo.RECEIPT, "1"), agent


async def decide(db, *, ago=LONG_AGO, **fields):
    await configure()
    await add(db, mail(utc_naive_now() - ago, **fields))
    return await look()


async def assert_quiet(receipt, agent) -> None:
    assert receipt["decision"] == "memory" and not receipt["task_id"]
    assert receipt["reason"].startswith("Вы сами подключили Gmail owner.box@example.test к Вере через Пульт.")
    assert await card() is None and not await st.find(alarm.KIND, "1")
    agent.assert_not_awaited()


async def assert_alarm(receipt) -> None:
    assert receipt["handover"] == "alarm" and await card() is not None
    assert (await st.find(alarm.KIND, "1"))["state"] == "pending"


@pytest.mark.parametrize("fields", [
    {"text": own_ru()},
    {"text": own_uk(), "subject": "Сповіщення системи безпеки"},
    {"text": own_en(), "subject": "Security alert"},
    {"text": copy_ru(), "subject": f"{SUBJECT} для аккаунта {BOX}", "account": SPARE},
    {"text": copy_uk(), "subject": f"Сповіщення системи безпеки для облікового запису {BOX}", "account": SPARE},
    {"text": copy_en(), "subject": f"Security alert for {BOX}", "account": SPARE},
])
async def test_own_access_is_closed_quietly(sqlite_db, one, fields):  # noqa: F811
    await connect(ago=LONG_AGO)
    await assert_quiet(*await decide(sqlite_db, **fields))


COPY = {"subject": f"{SUBJECT} для аккаунта {BOX}", "account": SPARE}


@pytest.mark.parametrize("change", [
    {"text": own_ru(app="itsrv.example")},
    {"text": own_ru(app="veranda.my.evil.example")},
    {"text": own_uk(app="not veranda.my")},
    {"text": copy_uk(app="not veranda.my"), "subject": f"Сповіщення системи безпеки для облікового запису {BOX}",
     "account": SPARE},
    {"text": own_ru(email=OTHER), "account": OTHER},
    {"text": own_ru(email=OTHER)},
    {**COPY, "text": copy_ru(email=OTHER), "subject": f"{SUBJECT} для аккаунта {OTHER}"},
    {**COPY, "text": copy_ru(email=OTHER)},
    {"sender": None},
    {"sender": "google.example"},
    {"text": f"[image: Google]\nПароль был изменён\n{BOX}\nПриложение veranda.my"},
    {"text": f"[image: Google]\nНовый вход в аккаунт\n{BOX}\nУстройство Windows"},
    {"subject": "Двухэтапная аутентификация включена"},
    {"subject": "Важное оповещение системы безопасности"},
])
async def test_anything_else_is_an_alarm(sqlite_db, one, change):  # noqa: F811
    await connect(ago=LONG_AGO)
    receipt, _ = await decide(sqlite_db, **change)
    await assert_alarm(receipt)


@pytest.mark.parametrize("connected", [
    LONG_AGO + own_grant.BEFORE + timedelta(seconds=30),  # long before the letter
    LONG_AGO - own_grant.AFTER - timedelta(seconds=30),  # long after the letter
])
async def test_access_outside_the_window_is_an_alarm(sqlite_db, one, connected):  # noqa: F811
    await connect(ago=connected)
    receipt, _ = await decide(sqlite_db)
    await assert_alarm(receipt)


async def test_only_the_finished_consent_counts(sqlite_db, one):  # noqa: F811
    await connect(ago=LONG_AGO, by="owner")  # the journal endpoint, an agent can reach it too
    receipt, _ = await decide(sqlite_db)
    await assert_alarm(receipt)


async def test_letter_before_the_record_waits_and_is_closed(sqlite_db, one):  # noqa: F811
    receipt, agent = await decide(sqlite_db, ago=timedelta(seconds=2))
    job = await st.find(jobs.INPUT, "1")
    assert receipt is None and job["waited"] and "fence" not in job
    wait = datetime.fromisoformat(job["due"]) - utc_naive_now()
    assert timedelta(seconds=20) < wait <= own_grant.GRACE
    agent.assert_not_awaited()
    await connect()
    await assert_quiet(*await look(waited=True))


async def test_letter_without_a_record_waits_once_and_alarms(sqlite_db, one):  # noqa: F811
    receipt, _ = await decide(sqlite_db, ago=timedelta(seconds=2))
    assert receipt is None
    receipt, _ = await look(waited=True)
    await assert_alarm(receipt)


async def test_a_foreign_app_does_not_wait(sqlite_db, one):  # noqa: F811
    receipt, _ = await decide(sqlite_db, ago=timedelta(seconds=2), text=own_ru(app="itsrv.example"))
    await assert_alarm(receipt)


async def test_failed_record_does_not_break_the_connection(monkeypatch, caplog):
    monkeypatch.setattr(oa, "record", AsyncMock(side_effect=OperationalError("x", {}, OSError())))
    await own_grants.remember_grant(BOX, "gmail")
    assert "not in the journal" in caplog.text and BOX not in caplog.text
