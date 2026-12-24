"""Who really sent a letter, by the verdict Gmail itself wrote on it."""
from __future__ import annotations

import re
from email.utils import getaddresses
from typing import Any

from vera_shared.office.mail_intake.ci_mail import failure_repo

# GitHub names the reason of a notification in Cc (docs: "Email notification headers").
# Issues, pull requests, discussions, releases and comments carry other reasons.
_CI_REASON = "ci_activity@noreply.github.com"
_COMMENT = re.compile(r"\([^()]*\)")
# Gmail quotes a piece of the signature when it contains "/". Base64 cannot hide a verdict.
_SIGNATURE = re.compile(r'\bheader\.b="[A-Za-z0-9+/=]+"', re.I)


def _values(payload: dict[str, Any], name: str) -> list[str]:
    return [str(h.get("value", "")) for h in payload.get("headers") or []
            if str(h.get("name", "")).lower() == name]


def _authenticated(result: str, domain: str) -> bool:
    """The sender controls parts of this line: any other quote, bracket or second DMARC is a refusal."""
    plain = _SIGNATURE.sub("header.b=x", result)
    if '"' in plain:
        return False
    plain = _COMMENT.sub(" ", plain)
    if "(" in plain or ")" in plain:
        return False
    host = re.escape(domain)
    server, *verdicts = (part.strip() for part in plain.split(";"))
    dmarc = [part for part in verdicts if "dmarc" in part.lower()]
    return (server.lower() == "mx.google.com" and len(dmarc) == 1
            and bool(re.fullmatch(rf"dmarc=pass\s+header\.from={host}", dmarc[0], re.I))
            and any(re.fullmatch(rf"dkim=pass\s+header\.i=[^\s@]*@(?:[\w-]+\.)*{host}(?:\s+header\.[sb]=\S+)*", part, re.I)
                    for part in verdicts))


def verified_sender(payload: dict[str, Any]) -> str | None:
    """Domain of the only From address when Gmail confirmed both its DMARC and its own DKIM signature."""
    senders = getaddresses(_values(payload, "from"))
    results = _values(payload, "authentication-results")
    if len(senders) != 1 or not results:
        return None
    domain = senders[0][1].rpartition("@")[2].lower()
    return domain if domain and _authenticated(results[0], domain) else None


def ci_unproven(payload: dict[str, Any]) -> bool:
    """True for a "run failed" letter without GitHub's signature and CI reason. Others are not judged."""
    senders, subjects = _values(payload, "from"), _values(payload, "subject")
    if not any(failure_repo(sender, subject) for sender in senders for subject in subjects):
        return False
    copies = {address.lower() for _, address in getaddresses(_values(payload, "cc"))}
    # Gmail puts its own header on top; the lower ones may come with the letter.
    results = _values(payload, "authentication-results")
    return not (len(senders) == len(subjects) == 1 and _CI_REASON in copies
                and results and _authenticated(results[0], "github.com"))
