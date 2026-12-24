"""A letter about the owner's own login from the laptop where the Pult is open. Any doubt keeps the alarm."""
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from vera_shared.ingest.envelope import message_body

from dashboard.console import known_browsers
from dashboard.console.inbox.policy import Row
from dashboard.console.studio_team import state as st

# Only this letter says "login" and nothing else. A changed password, 2FA, key or e-mail has another subject.
SENDER = "notify.cloudflare.com"
SUBJECT = "[Alert] New login from a different IP address"
_LETTER = re.compile(
    r"Your account was accessed from a new IP address\b[^\n]*\n.{0,300}?\nAccess details\n"
    r"- Email: (?P<email>\S+)\n- Time: (?P<time>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) UTC\n"
    r"- IP address: (?P<ip>\S+)\n- Browser: (?P<browser>[^\n]+)\n", re.S)
_CHROME = re.compile(r"Chrome/(\d+)")
# The address changes, so an old visit to the Pult proves nothing.
WINDOW = timedelta(hours=2)
DELAY = timedelta(hours=1)
SKEW = timedelta(minutes=2)


async def own_login(row: Row) -> str | None:
    """The reason to store instead of an alarm, or None."""
    meta = row.get("meta") or {}
    if (row["source"] != "gmail" or meta.get("direction") != "received"
            or meta.get("sender_verified") != SENDER or meta.get("subject") != SUBJECT):
        return None
    found = _LETTER.match(message_body(row.get("content")).replace("\r\n", "\n").lstrip())
    if not found or found["email"].casefold() != (row.get("account") or "").casefold():
        return None
    browser = found["browser"].strip()
    if "Windows NT" not in browser:  # both laptops run Windows; a phone or a cloud browser is not a laptop
        return None
    try:
        login = datetime.fromisoformat(found["time"])
    except ValueError:
        return None
    if not login - SKEW <= row["received_at"] <= login + DELAY:
        return None
    seen = await known_browsers.last_seen(found["ip"], browser)
    if seen is None or seen < login - WINDOW:
        return None
    chrome = _CHROME.search(browser)
    name = f"Chrome {chrome[1]} на Windows" if chrome else "браузер на Windows"
    at = login.replace(tzinfo=UTC).astimezone(st.TZ)
    return f"Ваш вход в Cloudflare с ноутбука в {at:%H:%M}. {name}, адрес тот же, что у Пульта"
