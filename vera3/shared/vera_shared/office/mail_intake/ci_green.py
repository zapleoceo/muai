"""Стал ли зелёным прогон, сбой которого уже записан в карточку. Ответ хранится в строке журнала."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

import httpx

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_mail import OfficeMailItemRow
from vera_shared.office.mail_intake import ci_github, ci_rules
from vera_shared.timeutil import parse_iso_naive, utc_naive_now

log = logging.getLogger(__name__)
EVERY = timedelta(minutes=10)  # один прогон и до двух запросов: лимит GitHub общий со сторожем


def is_green(item: OfficeMailItemRow) -> bool:
    return (item.data or {}).get("later") in (ci_rules.SUCCEEDED, ci_rules.SUPERSEDED)


def _checked(item: OfficeMailItemRow) -> datetime:
    raw = (item.data or {}).get("later_at")
    return parse_iso_naive(raw) if raw else item.created_at


async def look_again(items: list[OfficeMailItemRow],
                     transport: httpx.AsyncBaseTransport | None = None) -> None:
    """Не чаще раза в EVERY на весь список; первым идёт тот, на кого не смотрели дольше всех."""
    now, red = utc_naive_now(), [item for item in items if not is_green(item)]
    asked = [_checked(item) for item in items if item.data]
    if not red or (asked and max(asked) > now - EVERY):
        return
    item = min(red, key=_checked)
    if _checked(item) > now - EVERY:
        return
    _, repo, run_id, _ = item.key.split(":")
    reason = None
    try:
        async with ci_github.client(transport) as http:
            run = await ci_github.fetch_run(http, repo, int(run_id))
            reason = ci_rules.skip_reason(run, None)
            if reason is None:
                reason = ci_rules.skip_reason(run, await ci_github.latest_on_branch(http, run))
    except ci_github.GithubUnavailable as e:
        log.warning("run %s/%s is not re-checked: %s", repo, run_id, e)
    async with get_session() as s:
        row = await s.get(OfficeMailItemRow, item.key)
        if row is not None:
            row.data = {**(row.data or {}), "later": reason, "later_at": now.isoformat()}
