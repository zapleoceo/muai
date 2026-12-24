"""A subscription belongs to an executor, not a Room task."""
from __future__ import annotations

import re

# Legacy callers send a sentence instead of a typed capacity reason.
# Admit only complete, single-cause phrases; never a sentence mentioning CI,
# another dependency, a decision or an owner's pause alongside the limit.
_ONLY = re.compile(
    r"(?:executor_quota|the limit of the session|"
    r"(?:сброс|жд[её]т сброса|жду сброса) (?:недельного )?лимита "
    r"(?:подписки(?: (?:claude|codex))?|claude|codex)"
    r"(?: на сервере)?(?: (?:\d{1,2}\.\d{2}(?:\.\d{4})? )?(?:в )?\d{1,2}:\d{2}(?: UTC| ICT)?)?|"
    r"жд[её]т лимита подписки(?: до \d{1,2}\.\d{2} \d{1,2}:\d{2}|, время сброса неизвестно)?"
    r")[.!]?",
    re.IGNORECASE,
)


def quota_only(reason: str | None) -> bool:
    """Recognize a quota-only wait; ambiguous compound reasons are dependencies."""
    return bool(reason and _ONLY.fullmatch(" ".join(reason.split())))
