"""Work hints shared by inbox display policy and the Jira route."""
from __future__ import annotations

import re

from vera_shared.inbox.contracts import Row
from vera_shared.office.areas import AreaRules, load_rules

STEP = re.compile(r"(?<!\w)(?:it[ ._-]?step|sintegrum|sinhrm|sintos|sinos|sin-\d+|step-\d+"
                  r"|ит[ ._-]?степ|айтистеп\w{0,2}|синос\w{0,2})(?!\w)", re.I)


def names_work(row: Row, rules: AreaRules | None = None) -> bool:
    """The text or the first triage points to IT STEP. It is a guess, the dispatcher checks it."""
    if (rules or load_rules()).is_work_project(row.get("project")):
        return True
    meta = row.get("meta") or {}
    hints = [meta.get(k) for k in ("subject", "from", "to", "chat_title", "window_title", "project_dir")]
    return any(STEP.search(str(v)) for v in (*hints, row.get("content") or "", *signals(row)) if v)


def signals(row: Row) -> list[Row]:
    return [s for s in (row.get("triage") or {}).get("signals") or [] if isinstance(s, dict)]
