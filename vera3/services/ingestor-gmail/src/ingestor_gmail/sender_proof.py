"""Did Gmail itself confirm that a letter signed as GitHub came from GitHub. Nothing is stored."""
from __future__ import annotations

import re
from typing import Any

from vera_shared.projects.source_identity import GITHUB_NOTIFICATION_SENDER

_COMMENT = re.compile(r"\([^()]*\)")
_DMARC = re.compile(r"dmarc=pass\s+header\.from=github\.com", re.I)


def _values(payload: dict[str, Any], name: str) -> list[str]:
    return [str(h.get("value", "")) for h in payload.get("headers") or []
            if str(h.get("name", "")).lower() == name]


def _dmarc_passed(result: str) -> bool:
    """The sender controls parts of this line, so quotes or a second verdict are not trusted."""
    server, *verdicts = (part.strip() for part in _COMMENT.sub(" ", result).split(";"))
    dmarc = [part for part in verdicts if "dmarc" in part.lower()]
    return (server.lower() == "mx.google.com" and '"' not in result
            and len(dmarc) == 1 and bool(_DMARC.fullmatch(dmarc[0])))


def github_unproven(payload: dict[str, Any]) -> bool:
    """True for a letter that names github.com as the sender without Gmail's own DMARC pass."""
    senders = _values(payload, "from")
    if not any("github.com" in sender.lower() for sender in senders):
        return False
    # Gmail puts its own header on top; the lower ones may come with the letter.
    results = _values(payload, "authentication-results")
    return not (len(senders) == 1 and GITHUB_NOTIFICATION_SENDER.fullmatch(senders[0].strip())
                and results and _dmarc_passed(results[0]))
