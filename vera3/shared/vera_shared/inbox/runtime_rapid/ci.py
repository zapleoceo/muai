"""Связь входящего с подтвержденной попыткой #197. Внешние уведомления не отправляем."""
from __future__ import annotations

import re
from datetime import timedelta

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_mail import OfficeMailItemRow as Signal
from vera_shared.inbox.contracts import Row
from vera_shared.office.mail_intake import ci_decision, ci_rules, ci_service, trust
from vera_shared.office.mail_intake.ci_mail import failure_repo
from vera_shared.timeutil import utc_naive_now

_RUN = re.compile(r"https://github\.com/([a-z0-9.-]+/[\w.-]+)/actions/runs/"
                  r"([1-9][0-9]{0,18})(?:/attempts/([1-9][0-9]{0,8}))?(?=$|[\s?#<>)\],.])", re.I)
_FAILURE = re.compile(r"(?i)run failed|ci failed|failed checks|failure|падени[ея]|упал|сбой")


def ci_notice(row: Row) -> bool:
    meta = row["meta"] or {}
    if row["source"] == "gmail":
        return bool(failure_repo(meta.get("from"), meta.get("subject")))
    text = row["content"] or ""
    return (row["source"] in ("telegram", "whatsapp", "zalo") and bool(_RUN.search(text))
            and bool(_FAILURE.search(text) or "/attempts/" in text))


async def ci_result(row: Row) -> Row:
    """Только чтение журнала. Второй канал не запускает ещё одну сверку и побудку."""
    meta = row["meta"] or {}
    unavailable = {"decision": "memory", "reason": "CI · проверка отключена или источник не разрешён"}
    if row["source"] == "gmail":
        # Только почтовый приём знает, какой номер попытки вернул GitHub для данного письма.
        repository = failure_repo(meta.get("from"), meta.get("subject"))
        if (not trust.trusted_mailbox(row["account"]) or repository not in trust.office_repos()
                or ci_service.mode() != "on"):
            return unavailable
        if row["at"] < utc_naive_now() - timedelta(days=1):
            return {"decision": "memory", "reason": "CI · за сутки подтверждение сбоя не поступило"}
        return {"decision": "pending", "reason": "CI · ожидается сверка попытки с GitHub"}
    hits = {(r.lower(), run, attempt) for r, run, attempt in _RUN.findall(row["content"] or "")
            if r.lower() in trust.office_repos()}
    if len(hits) != 1:
        return {"decision": "memory", "reason": "CI · нет однозначной ссылки на разрешённый прогон"}
    repository, run, attempt = hits.pop()
    prefix = f"ci:{repository}:{run}:"
    async with get_session() as s:
        entries = list(await s.scalars(select(Signal).where(
            Signal.kind == "ci", Signal.key.startswith(prefix, autoescape=True),
        ).order_by(Signal.created_at, Signal.key)))
    if attempt:
        entries = [item for item in entries if (parts := ci_rules.parse_key(item.key)) and parts[2] == int(attempt)]
    if len(entries) > 1:
        return {"decision": "memory", "reason": "CI · несколько попыток без точного номера, привязка неоднозначна"}
    if entries:
        item = entries[0]
        tasks = item.task_ids or []
        return {"decision": "action" if item.decision in ci_decision.LINKED and tasks else "memory",
                "reason": ci_decision.reason_text(item.decision, item.reason), "task_id": tasks[0] if tasks else None,
                "task_ids": tasks, "ci_key": item.key}
    if ci_service.mode() == "off":
        return unavailable
    if row["at"] < utc_naive_now() - timedelta(days=1):
        return {"decision": "memory", "reason": "CI · за сутки подтверждение сбоя не поступило"}
    return {"decision": "pending", "reason": "CI · ожидается сверка попытки с GitHub"}
