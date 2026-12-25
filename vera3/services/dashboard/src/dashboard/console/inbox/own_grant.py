"""Google's letter "an app got access" about the access the owner has just given to Vera in the Pult."""
from __future__ import annotations

import html
import re
from datetime import UTC, datetime, timedelta

from vera_shared.inbox import own_grants
from vera_shared.ingest.envelope import message_body
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox.policy import Row
from dashboard.console.studio_team import state as st
from dashboard.gmail_oauth_repo import mask_address

SENDER = "accounts.google.com"
# The name Google shows for Vera's OAuth client. Any other name, even a longer one with this inside, is an alarm.
_APP = r'"?veranda\.my"?'
_MAIL = r"(?P<email>[\w.+-]+@[\w.-]+\w)(?!\S)"
_LOGO = r"\[image: Google\] "
_OWN_SUBJECT = re.compile(r"Сповіщення системи безпеки|Оповещение системы безопасности|Security alert")
_COPY_SUBJECT = re.compile(
    r"(?:Сповіщення системи безпеки для облікового запису|Оповещение системы безопасности для аккаунта"
    r"|Security alert for) (?P<email>\S+)")
_OWN = re.compile(rf"(?:{_LOGO})?(?:"
                  rf"Ви надали додатку {_APP} доступ до деяких даних свого облікового запису Google"
                  rf"|У приложения {_APP} есть доступ к некоторым данным вашего аккаунта Google"
                  rf"|{_APP} was granted access to your Google Account) {_MAIL}")
# The recovery mailbox gets a copy: an introduction without square brackets, then the letter itself.
_COPY = re.compile(rf"(?:Це копія сповіщення|Это копия оповещения|This is a copy of a security alert)[^\[]*{_LOGO}(?:"
                   rf"{_APP} тепер має доступ до Вашого зв.язаного облікового запису Google"
                   rf"|Теперь у приложения {_APP} есть доступ к Вашему связанному аккаунту Google"
                   rf"|{_APP} was granted access to your linked Google Account) {_MAIL}")
BEFORE = timedelta(minutes=5)
# Google writes at the consent, the Pult records a little later, after it has exchanged the code.
AFTER = timedelta(minutes=2)
GRACE = timedelta(seconds=30)
_NAMES = {"gmail": "Gmail", "calendar": "Google Календарь"}


def granted_account(row: Row) -> str | None:
    """The Google account from a genuine letter about access for Vera's own app."""
    meta, mailbox = row.get("meta") or {}, (row.get("account") or "").strip().casefold()
    if (row["source"] != "gmail" or meta.get("direction") != "received" or meta.get("sender_verified") != SENDER
            or not mailbox):
        return None
    subject = str(meta.get("subject") or "").strip()
    if _OWN_SUBJECT.fullmatch(subject):
        expected, letter = mailbox, _OWN
    elif copy := _COPY_SUBJECT.fullmatch(subject):
        expected, letter = copy["email"].casefold(), _COPY
    else:
        return None
    found = letter.match(" ".join(html.unescape(message_body(row.get("content"))).split()))
    return expected if found and found["email"].casefold() == expected else None


async def known(row: Row) -> str | None:
    """The reason to store instead of an alarm, or None."""
    if not (account := granted_account(row)):
        return None
    scope = await own_grants.granted_scope(account, row["at"] - BEFORE, row["at"] + AFTER)
    if scope is None:
        return None
    at = row["at"].replace(tzinfo=UTC).astimezone(st.TZ)
    return (f"Вы сами подключили {_NAMES.get(scope, 'Google')} {mask_address(account)} к Вере через Пульт. "
            f"Письмо Google об этом доступе от {at:%H:%M}, тревога не нужна")


async def wait_until(row: Row) -> datetime | None:
    """The letter may overtake the record by seconds. When to look again, or None to decide now."""
    now, until = utc_naive_now(), row["at"] + GRACE
    if not now < until <= now + GRACE + timedelta(seconds=5) or not granted_account(row) or await known(row):
        return None
    return until
