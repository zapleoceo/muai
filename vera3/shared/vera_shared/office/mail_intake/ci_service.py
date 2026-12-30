"""Письма CI сверяются с GitHub и направляются держателю исходной карточки.

При отсутствии карточки инцидент создаётся для основной ветки или упавшей выкладки.
Обычный сбой рабочей ветки остаётся в журнале с причиной branch_without_card.

Включается `OFFICE_MAIL_INTAKE=on`; `dry` — сухой прогон: всё то же, но вместо события, побудки
и карточки только запись в журнал «что сделал бы». Первый проход ставит курсор на последнее письмо.
Границы доверия (`trust`), по порядку: ящик из `OFFICE_MAIL_ACCOUNTS` — фильтр прямо в SQL;
отправитель notifications@github.com; репозиторий из `OFFICE_MAIL_REPOS` — до чтения текста,
запроса к GitHub, поиска карточек и записи в журнал. В комнату идут только
факты API GitHub. Сверка — до транзакции; журнал, событие, побудка и
курсор — одной транзакцией на письмо. Исчерпан общий лимит GitHub — проход стоит; отдельный
прогон недоступен — `MAX_ATTEMPTS` попыток, затем письмо пропускается с отметкой в журнале.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared import flags
from vera_shared.db import studio_state as st
from vera_shared.db.engine import get_session
from vera_shared.office.mail_intake import (
    ci_github,
    ci_mark_proof,
    ci_pending_green,
    ci_resolve,
    ci_rules,
    trust,
)
from vera_shared.office.mail_intake import repository as repo
from vera_shared.office.mail_intake.ci_github import GithubRateLimited, GithubUnavailable, RunFacts
from vera_shared.office.mail_intake.ci_mail import CiMail, failure_repo, run_from_text
from vera_shared.room.jira_only import is_jira_only
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
CONSUMER = "office-mail-ci"
BATCH = 20
MAX_CARDS = 50
MAX_ATTEMPTS = 50
JIRA_ONLY_REASON = "jira_only"
RESOLVED = "already_resolved"
_attempts: dict[int, int] = {}  # письмо → неудачные сверки; сбрасывается рестартом, не копится


@dataclass(frozen=True)
class Verified:
    run: RunFacts
    prs: tuple[int, ...]
    skip: str | None
    jobs: tuple[str, ...] = ()
    mark_proof: dict[str, Any] | None = None
    outside: str | None = None


def mode() -> str:
    """off | on | dry; неизвестное значение — off."""
    return flags.mode("OFFICE_MAIL_INTAKE")


async def _verify(http: httpx.AsyncClient, ci: CiMail) -> Verified:
    run = await ci_github.fetch_run(http, ci.repo, ci.run_id)
    skip = ci_rules.skip_reason(run, None)
    if skip:
        return Verified(run, run.pr_numbers, skip, mark_proof=ci_mark_proof.for_run(run, run, skip))
    newest = await ci_github.latest_on_branch(http, run)
    skip = ci_rules.skip_reason(run, newest)
    if skip:
        return Verified(run, run.pr_numbers, skip,
                        mark_proof=ci_mark_proof.for_run(run, newest, skip))
    # У прогона слитого PR и у ручного запуска GitHub номер не отдаёт: без него завелась бы вторая карточка.
    prs = run.pr_numbers or await ci_github.prs_of_run(http, run)
    if await ci_resolve.already_shipped(http, run, prs):
        return Verified(run, prs, RESOLVED)
    jobs, outside = await ci_github.failed_jobs(http, run)
    return Verified(run, prs, None, jobs, outside=outside)


def _concerns(card, verified: Verified, wanted: set[str], revision: dict | None) -> bool:
    if ci_rules.concerns(card.refs, verified.run, wanted):
        return True
    # The QA submission API validates the project and lease, but does not require a URL in refs.
    return repo.qa_matches(card, verified.run.repo, verified.run.head_sha, verified.prs, revision)


def _incident(v: Verified) -> bool:
    """A workflow named Deploy may also run ordinary PR tests. Use failed jobs, not its title."""
    run = v.run
    if run.event in {"deployment", "deployment_status"} or any(
        job.strip().casefold() == "deploy" for job in v.jobs
    ):
        return True
    if run.event.startswith("pull_request") or run.event == "merge_group":
        return False
    default = "main" if run.repo.casefold() in {"zapleoceo/sim", "zapleoceo/veranda_my"} else "master"
    return run.head_branch == default


async def _route(s: AsyncSession, v: Verified, key: str, now: datetime, dry: bool,
                 ) -> tuple[str, list[str], str | None]:
    text = ci_rules.summary(v.run, v.prs, v.jobs, v.outside)
    data = {"repo": v.run.repo, "run_id": v.run.run_id, "run_attempt": v.run.run_attempt,
            "head_sha": v.run.head_sha, "workflow": v.run.workflow_id, "prs": list(v.prs), "jobs": list(v.jobs)}
    wanted = ci_rules.targets(v.run, v.prs)
    cards = await repo.live_cards(s)
    revisions = await repo.current_qa(s, [c.task_id for c in cards if not ci_rules.concerns(c.refs, v.run, wanted)])
    hits = [c for c in cards if _concerns(c, v, wanted, revisions.get(c.task_id))]
    # A real development card is the source of the work; never start a second incident for it.
    hits.sort(key=lambda c: c.created_by == repo.AGENT)
    if dry:
        if hits:
            source = [c for c in hits if c.created_by != repo.AGENT] or hits[:1]
            return "would_notify", [c.task_id for c in source[:MAX_CARDS]], None
        new_id = ci_rules.task_id_for(v.run, v.prs)
        if is_jira_only(ci_rules.project_of(v.run.repo), new_id):
            return "ignored", [], JIRA_ONLY_REASON
        if not _incident(v):
            return "ignored", [], "branch_without_card"
        return "would_open_card", [new_id], None
    touched: list[str] = []
    for card in hits[:MAX_CARDS]:
        if touched and card.created_by == repo.AGENT:
            break
        row = await repo.lock_card(s, card.task_id)
        if row is None:
            continue
        if not ci_rules.concerns(row.refs, v.run, wanted) and not _concerns(
                row, v, wanted, (await repo.current_qa(s, [row.task_id])).get(row.task_id)):
            continue
        holder = ci_rules.live_holder(row.lease_holder, row.lease_until, now)
        author = row.created_by if row.created_by != repo.AGENT else None
        await repo.mark_failure(s, row, key=key, text=text, data=data, to_agent=holder or author)
        touched.append(row.task_id)
    if touched:
        return "notified", touched, None
    if is_jira_only(ci_rules.project_of(v.run.repo), ci_rules.task_id_for(v.run, v.prs)):
        return "ignored", [], JIRA_ONLY_REASON
    if not _incident(v):
        return "ignored", [], "branch_without_card"
    row = await repo.open_card(
        s, task_id=ci_rules.task_id_for(v.run, v.prs), title=ci_rules.card_title(v.run, v.prs, v.outside),
        project=ci_rules.project_of(v.run.repo), refs=ci_rules.card_refs(v.run, v.prs),
        next_action=ci_rules.next_action(v.run, v.outside), now=now)
    if row is None:  # IT STEP ведётся только в Jira: письмо обработано без карточки
        return "ignored", [], JIRA_ONLY_REASON
    event = await repo.mark_failure(s, row, key=key, text=text, data=data, to_agent=None)
    await repo.prepare_ci(row, event, f"{text}\n{ci_rules.next_action(v.run, v.outside)}")
    return "card_opened", [row.task_id], None


async def _record(event_id: int, key: str, v: Verified | None, reason: str | None,
                  dry: bool = False) -> str:
    """v=None — прогон недоступен после повторов: журнал и сдвиг курсора."""
    now = utc_naive_now()
    async with st.atomic(), st._use() as s:
        at = await repo.lock_cursor(s, CONSUMER)
        if at is not None and at >= event_id:
            return "duplicate"
        prior = await repo.seen(s, key)
        # A notification may arrive again when its previously pending attempt finishes.
        # That is the first real result, not a duplicate of the pending observation.
        resolving_pending = (not dry and prior is not None and prior.decision == "ignored"
                             and prior.reason == "pending" and v is not None
                             and v.skip != "pending")
        if prior is not None and not resolving_pending:
            decision = "duplicate"
            tasks = list(prior.task_ids) if prior.decision in ("notified", "card_opened") else []
        elif v is None or v.skip:
            decision, tasks, reason = "ignored", [], reason or (v.skip if v else None)
        else:
            decision, tasks, reason = await _route(s, v, key, now, dry)
        if decision != "duplicate":
            proof = v.mark_proof if v and not dry and decision == "ignored" else None
            if resolving_pending and prior is not None:
                # Keep the unique journal key, replacing only its preliminary result.
                prior.decision, prior.reason = decision, reason
                prior.task_ids, prior.data = tasks, proof
            else:
                await repo.add_item(s, key=key, kind="ci", decision=decision, reason=reason,
                                    task_ids=tasks, now=now, data=proof)
        if not dry:
            await repo.bind_attempt(s, event_id, key, tasks, now)
        await repo.set_cursor(s, CONSUMER, event_id, now)
    return decision


async def _advance(event_id: int) -> None:
    async with get_session() as s:
        await repo.set_cursor(s, CONSUMER, event_id, utc_naive_now())


async def _batch() -> list[repo.Mail] | int:
    """Письма после курсора; число — курсора не было, он поставлен на это письмо."""
    async with get_session() as s:
        at = await repo.cursor(s, CONSUMER)
        if at is None:
            newest = await repo.newest_event_id(s)
            await repo.set_cursor(s, CONSUMER, newest, utc_naive_now())
            return newest
        return await repo.events_after(s, at, BATCH, trust.personal_accounts())


async def _signal(mail: repo.Mail) -> CiMail | None:
    if not trust.trusted_mailbox(mail.account):
        return None
    repository = failure_repo(mail.sender, mail.subject)
    if not repository or repository not in trust.office_repos():
        return None
    async with get_session() as s:
        text = await repo.mail_text(s, mail)
    return run_from_text(repository, text) if text else None


async def run_once(transport: httpx.AsyncBaseTransport | None = None,
                   on_bound: Callable[[int], object] | None = None) -> dict[str, Any]:
    """on_bound получает id письма после сохранения его решения; в сухом прогоне решений нет."""
    current = mode()
    if current == "off":
        return {"mode": "off"}
    batch = await _batch()
    if isinstance(batch, int):
        return {"mode": current, "cursor_initialized": batch}
    done: dict[str, int] = {}
    async with ci_github.client(transport) as http:
        for mail in batch:
            event_id = mail.id
            ci = await _signal(mail)
            if ci is None:
                await _advance(event_id)
                continue
            try:
                verified: Verified | None = await _verify(http, ci)
            except GithubRateLimited as e:
                log.warning("office mail intake: GitHub rate limit, retry next pass: %s", e)
                done["stopped"] = event_id
                break
            except GithubUnavailable as e:
                tries = _attempts[event_id] = _attempts.get(event_id, 0) + 1
                log.warning("office mail intake: run %s/%s unavailable (%d/%d): %s",
                            ci.repo, ci.run_id, tries, MAX_ATTEMPTS, e)
                if tries < MAX_ATTEMPTS:
                    done["stopped"] = event_id
                    break
                verified = None
            _attempts.pop(event_id, None)
            key = f"ci-unverified:{ci.repo}:{ci.run_id}" if verified is None else \
                ci_rules.ci_key(verified.run)
            decision = await _record(event_id, key, verified,
                                     "run_unavailable" if verified is None else None,
                                     dry=current == "dry")
            done[decision] = done.get(decision, 0) + 1
            if on_bound and current == "on":
                on_bound(event_id)
        if on_bound and current == "on" and not done.get("stopped"):
            await ci_pending_green.recheck(http)
    return {"mode": current, **done}
