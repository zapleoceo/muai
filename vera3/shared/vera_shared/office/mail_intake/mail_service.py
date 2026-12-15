"""Проход обычных писем: правила → дешёвая модель через Брокер → карточка исполнителю или владельцу.

Включается `OFFICE_MAIL_ROUTE=on`, берёт только ящики из `OFFICE_MAIL_ACCOUNTS`. Свой курсор
`office-mail-personal`: ветка CI и эта не мешают друг другу. Письма GitHub о падении CI здесь
пропускаются — их ведёт `ci_service`. Модель зовётся до транзакции; карточка, вопрос
владельцу или побудка, журнал и курсор — одной транзакцией. Брокер недоступен — проход стоит.
"""
from __future__ import annotations

import hashlib
import logging
import os
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.office.mail_intake import mail_repo, mail_rules, trust
from vera_shared.office.mail_intake import repository as repo
from vera_shared.office.mail_intake.ci_mail import parse_ci_mail
from vera_shared.office.mail_intake.ci_service import Mail
from vera_shared.office.mail_intake.mail_model import ModelUnavailable, classify
from vera_shared.office.mail_intake.mail_rules import Verdict
from vera_shared.room.messages import add_message
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
CONSUMER = "office-mail-personal"
BATCH = 20
NEXT_ACTION = "Прочитать письмо по ссылке на событие Веры и сделать, что в нём просят."


def enabled() -> bool:
    return os.environ.get("OFFICE_MAIL_ROUTE", "off").strip().lower() == "on"


def task_id_for(source_key: str) -> str:
    return "mail-" + hashlib.sha256(source_key.encode()).hexdigest()[:16]


async def _record(mail: Mail, meta: dict[str, Any] | None, v: Verdict) -> str:
    now = utc_naive_now()
    async with get_session() as s:
        at = await repo.lock_cursor(s, CONSUMER)
        if (at is not None and at >= mail.event_id) or await repo.seen(s, mail.source_key):
            return "duplicate"
        projects = set(await mail_repo.recent_projects(s, now))
        cands = await mail_repo.candidates(s, v.project)
        decision, tasks = mail_rules.route(v, projects, cands), []
        if decision != "ignore":
            subject = str((meta or {}).get("subject") or "")[:200]
            row = await repo.open_card(
                s, task_id=task_id_for(mail.source_key), title=v.title or subject or "Письмо",
                project=v.project or "Office", now=now, next_action=NEXT_ACTION,
                refs=[{"kind": "event", "ref": f"events:{mail.event_id}",
                       "excerpt": f"Письмо: {subject}"[:300]}])
            tasks = [row.task_id]
            if decision == "assign":
                (who,) = tuple(cands)
                row.responsible = who
                await add_message(s, room=row.room, message_id=f"{row.task_id}-assign",
                                  from_agent=repo.AGENT, to_agent=who, task_id=row.task_id,
                                  status="request", body=f"Новая задача из почты: {row.title}")
            else:
                await mail_repo.ask_owner(s, row, mail_rules.owner_question(meta, v), now)
        await repo.add_item(s, key=mail.source_key, kind="mail", event_id=mail.event_id,
                            source_key=mail.source_key, decision=decision, reason=v.reason,
                            task_ids=tasks, now=now,
                            data={"is_task": v.is_task, "project": v.project, "role": v.role,
                                  "confidence": v.confidence})
        await repo.set_cursor(s, CONSUMER, mail.event_id, now)
    return decision


async def _advance(event_id: int) -> None:
    async with get_session() as s:
        await repo.set_cursor(s, CONSUMER, event_id, utc_naive_now())


async def _batch() -> tuple[list[tuple[Mail, str | None]], int | None]:
    async with get_session() as s:
        at = await repo.cursor(s, CONSUMER)
        if at is None:
            newest = await repo.newest_event_id(s)
            await repo.set_cursor(s, CONSUMER, newest, utc_naive_now())
            return [], newest
        rows = await repo.events_after(s, at, BATCH, trust.personal_accounts())
        return [(Mail(r.id, f"gmail:{r.account}:{r.source_event_id}", r.metadata_,
                      r.content_text or "", r.account), r.account) for r in rows], None


async def run_once() -> dict[str, Any]:
    if not enabled():
        return {"mode": "off"}
    batch, initialized = await _batch()
    if initialized is not None:
        return {"mode": "on", "cursor_initialized": initialized}
    accounts, done = trust.personal_accounts(), {}
    for mail, account in batch:
        skip = mail_rules.prefilter(mail.metadata, account, accounts)
        if skip or parse_ci_mail(mail.metadata, mail.text) is not None:
            await _advance(mail.event_id)
            continue
        async with get_session() as s:
            projects = await mail_repo.recent_projects(s, utc_naive_now())
        try:
            verdict = await classify(mail.metadata, mail.text, projects, mail.event_id)
        except ModelUnavailable as e:
            log.warning("office mail route: model unavailable, retry next pass: %s", e)
            done["stopped"] = mail.event_id
            break
        decision = await _record(mail, mail.metadata, verdict)
        done[decision] = done.get(decision, 0) + 1
    return {"mode": "on", **done}
