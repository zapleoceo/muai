"""Letters about a login: is it the owner's own device. Any doubt keeps the alarm."""
from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import UTC, timedelta
from email.utils import parseaddr

from vera_shared.inbox import owner_actions
from vera_shared.ingest.envelope import message_body

from dashboard.console import known_browsers
from dashboard.console.inbox.policy import Row
from dashboard.console.inbox.security import Notice
from dashboard.console.studio_team import state as st


@dataclass(frozen=True)
class Letter:
    """One known letter. A changed password, 2FA, key or e-mail has another subject and never fits."""

    system: str
    title: str
    subject: str
    body: str


# `device` is required, then `ip` or `place`. `email`, when named, must be the mailbox itself.
_META = r"(?:usually use\.|обычно не используете\.) (?P<device>[^·]+ · [^·]+) · (?P<place>[^·]+?) [A-Z][a-z]+ \d{1,2} at "
LETTERS = {
    "notify.cloudflare.com": Letter(
        "cloudflare", "Cloudflare", r"\[Alert\] New login from a different IP address",
        r"Access details - Email: (?P<email>\S+) - Time: [\d: -]+ UTC - IP address: (?P<ip>\S+)"
        r" - Browser: (?P<device>.+?) Not you\?"),
    "vercel.com": Letter(
        "vercel", "Vercel", r"New sign-in detected on your Vercel account",
        r"Your Vercel account (?P<email>\S+) was recently signed-in .+? Browser: (?P<device>.+?) (?:Device: .*?)?"
        r"IP: (?P<ip>\S+)"),
    "openrouter.ai": Letter(
        "openrouter", "OpenRouter", r"Unrecognized device signed in to your OpenRouter account",
        r"Device type: (?P<device>.+?) Location: [^()]+ \((?P<ip>[^()\s]+)\) Time:"),
    "auth.opera.com": Letter(
        "opera", "Opera", r"Выполнен вход в вашу учетную запись Opera",
        r"(?P<device>Браузер: .+? OS: .+?) IP: (?P<ip>\S+)"),
    "x.ai": Letter(
        "grok", "Grok", r"New login to your Grok Account",
        r"IP address: (?P<ip>\S+) Location: .+? Browser: (?P<device>.+?) If you notice"),
    "mail.instagram.com": Letter(
        "instagram", "Instagram", r"New login to Instagram from .+|Новый вход в Instagram через .+", _META),
    "mail.threads.net": Letter("threads", "Threads", r"New login to Threads from .+", _META),
    "link.com": Letter(
        "link", "Link", r"New login from .+|Новый вход с .+",
        r"(?:Device: |не требуется\. )(?P<device>\w+ \([^()]+\)) (?:- Location: )?(?P<place>[^\d()]+?)"
        r" (?:- When:|\d{1,2} \w+ \d{4})"),
    "tm.openai.com": Letter(
        "openai", "OpenAI", r"New sign-in to your OpenAI account",
        r"Approximate location : (?P<place>.+?) Device : (?P<device>.+?) If this was you"),
}
_NAMES = {"windows": "Windows", "ios": "iPhone", "mac": "Mac", "android": "Android", "linux": "Linux", "app": "Приложение"}
_FROM = {"windows": " с ноутбука", "android": " с телефона"}
# The address changes, so an old visit to the Pult proves nothing.
WINDOW = timedelta(hours=2)
DELAY = timedelta(hours=1)
SKEW = timedelta(minutes=2)


def parse(domain: str, row: Row) -> Notice | None:
    """Device and address, or the city when the letter has no address."""
    letter, account = LETTERS.get(domain), (row.get("account") or "").strip().casefold()
    if not letter or not account or not re.fullmatch(letter.subject, str((row.get("meta") or {}).get("subject") or "")):
        return None
    found = re.search(letter.body, " ".join(html.unescape(message_body(row.get("content"))).split()))
    if not found or (facts := found.groupdict()).get("email", account).casefold() != account:
        return None
    device = known_browsers.device_of(facts["device"])
    where = {"ip": facts["ip"]} if "ip" in facts else {"place": facts["place"].casefold()}
    try:
        params = owner_actions.clean_params({"device": device, **where})
    except ValueError:
        return None
    return Notice(letter.system, account, owner_actions.LOGIN, params)


def notice(row: Row) -> Notice | None:
    """Only when Gmail confirmed the sender's signature (`sender_verified`)."""
    meta = row.get("meta") or {}
    if row["source"] != "gmail" or meta.get("direction") != "received":
        return None
    return parse(str(meta.get("sender_verified") or ""), row)


def past_notice(row: Row) -> Notice | None:
    """A letter from before `sender_verified`: the owner vouched for it himself."""
    return parse(parseaddr(str((row.get("meta") or {}).get("from") or ""))[1].rpartition("@")[2].lower(), row)


async def known(row: Row) -> str | None:
    """The reason to store instead of an alarm, or None."""
    if not (found := notice(row)):
        return None
    login = row["at"]
    if not login - SKEW <= row["received_at"] <= login + DELAY:
        return None
    params, why = found.params, None
    if "ip" in params:
        seen = await known_browsers.last_seen(params["ip"], params["device"])
        if seen and seen >= login - WINDOW:
            why = "адрес и устройство те же, что у Пульта"
    if not why and await owner_actions.confirmed_login(found.system, found.account, params, row["received_at"]):
        why = "вы уже подтверждали это устройство"
    if not why:
        return None
    system, browser = params["device"].split("-")
    title = next(letter.title for letter in LETTERS.values() if letter.system == found.system)
    at = login.replace(tzinfo=UTC).astimezone(st.TZ)
    return (f"Ваш вход в {title}{_FROM.get(system, '')} в {at:%H:%M}. "
            f"{_NAMES.get(browser, browser.capitalize())} на {_NAMES[system]}, {why}")
