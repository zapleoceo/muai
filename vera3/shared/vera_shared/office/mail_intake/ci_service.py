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
    ci_decision,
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
    resolved: ci_resolve.Resolution | None = None


def mode() -> str:
    """off | on | dry; неизвестное значение — off."""
    return flags.mode("OFFICE_MAIL_INTAKE")


async def _verify(http: httpx.AsyncClient, ci: CiMail) -> Verified:
    run = await ci_github.fetch_run(http, ci.repo, ci.run_id, ci.attempt)
    skip = ci_rules.skip_reason(run, None)
    if skip:
        return Verified(run, run.pr_numbers, skip, mark_proof=ci_mark_proof.for_run(run, run, skip))
    prs = run.pr_numbers or await ci_github.prs_of_run(http, run)
    source_jobs = await ci_github.attempt_jobs(http, run)
    jobs, outside = source_jobs.summary()
    newest = await ci_github.latest_on_branch(http, run, completed=False)
    if (newest is not None and (proof := ci_mark_proof.for_run(run, newest, ci_rules.SUPERSEDED))
            and await _replacement(http, run, newest, prs, source_jobs)):
        return Verified(run, prs, ci_rules.SUPERSEDED, jobs, proof, outside)
    resolved = await ci_resolve.mail_resolution(http, run, prs)
    if resolved:
        return Verified(run, prs, RESOLVED, jobs, outside=outside, resolved=resolved)
    return Verified(run, prs, None, jobs, outside=outside)


async def _replacement(
    http: httpx.AsyncClient, run: RunFacts, newest: RunFacts, prs: tuple[int, ...], jobs: ci_github.AttemptJobs,
) -> bool:
    if not jobs.complete or not (run.never_started or jobs.failures()):
        return False
    if run.event == "pull_request":
        if len(prs) != 1 or prs != (newest.pr_numbers or await ci_github.prs_of_run(http, newest)):
            return False
        try:
            if await ci_github.pull_head(http, run.repo, prs[0]) != newest.head_sha:
                return False
        except GithubRateLimited:
            raise
        except GithubUnavailable:
            return False
    try:
        return await ci_github.covers_jobs(http, newest, jobs)
    except GithubRateLimited:
        raise
    except GithubUnavailable:
        return False


def _concerns(card, verified: Verified, wanted: set[str], revision: dict | None, *, historic: bool = False) -> bool:
    if ci_rules.concerns(card.refs, verified.run, wanted):
        return True
    # The QA submission API validates the project and lease, but does not require a URL in refs.
    if historic:
        return repo.qa_pull_matches(card, verified.run.repo, verified.prs, revision)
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
    historic = v.skip in (ci_rules.SUPERSEDED, RESOLVED)
    if historic and v.prs:
        wanted = {f"https://github.com/{v.run.repo}/pull/{pr}" for pr in v.prs}
    cards = await repo.live_cards(s, include_done=historic)
    if historic:
        cards = [card for card in cards
                 if card.created_by != repo.AGENT and repo.development_project_matches(card, v.run.repo)]
    revisions = await repo.current_qa(s, [c.task_id for c in cards if not ci_rules.concerns(c.refs, v.run, wanted)])
    hits = [c for c in cards if _concerns(c, v, wanted, revisions.get(c.task_id), historic=historic)]
    if historic:
        return "ignored", [c.task_id for c in hits[:MAX_CARDS]], v.skip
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
    delivered = False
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
        delivered |= bool(holder or author)
    if touched:
        return "notified", touched, "dispatched" if delivered else "linked_existing"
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
                  dry: bool = False) -> tuple[str, bool]:
    """v=None — прогон недоступен после повторов: журнал и сдвиг курсора."""
    now = utc_naive_now()
    async with st.atomic(), st._use() as s:
        at = await repo.lock_cursor(s, CONSUMER)
        if at is not None and at >= event_id:
            return "duplicate", False
        prior = await repo.seen(s, key)
        legacy_unproven = False
        if prior is None and v is not None:
            legacy = await repo.seen(s, ci_rules.legacy_key(v.run))
            if legacy is not None:
                data = legacy.data or {}
                old_sha = (data.get(ci_decision.FACTS) or {}).get("sha")
                if not old_sha and ci_mark_proof.valid(data, legacy.key, legacy.reason):
                    old_sha = data[ci_mark_proof.PROOF]["source"]["sha"]
                if not isinstance(old_sha, str) or not ci_github.SHA.fullmatch(old_sha):
                    old_sha = None
                if not old_sha or old_sha == v.run.head_sha:
                    prior = legacy
                    legacy_unproven = old_sha is None and legacy.decision in ci_decision.LINKED
        # A notification may arrive again when its previously pending attempt finishes.
        # That is the first real result, not a duplicate of the pending observation.
        resolving_pending = (not dry and prior is not None and prior.decision == "ignored"
                             and prior.reason == "pending" and v is not None
                             and v.skip != "pending")
        if legacy_unproven:
            decision, reason, tasks = "ignored", ci_decision.UNPROVEN_LEGACY, []
        elif prior is not None and not resolving_pending:
            decision, reason, tasks = prior.decision, prior.reason, list(prior.task_ids)
            if reason in (ci_rules.SUCCEEDED, ci_rules.SUPERSEDED) and (not v or v.skip != reason or not v.mark_proof):
                reason = ci_decision.UNCONFIRMED_COPY
        elif v is None or v.skip and v.skip not in (ci_rules.SUPERSEDED, RESOLVED):
            decision, tasks, reason = "ignored", [], reason or (v.skip if v else None)
        else:
            decision, tasks, reason = await _route(s, v, key, now, dry)
        duplicate = prior is not None and not resolving_pending
        legacy_alias = prior is not None and prior.key != key
        if not duplicate or legacy_alias:
            data = (None if dry or v is None else {
                ci_decision.FACTS: ci_decision.evidence(v.run, v.prs, v.jobs), **(v.mark_proof or {}),
            })
            if data is not None and v is not None and v.resolved is not None:
                data["resolution"] = v.resolved.data()
            if resolving_pending and prior is not None and not legacy_alias:
                prior.decision, prior.reason = decision, reason
                prior.task_ids, prior.data = tasks, data
            else:
                stored_reason = prior.reason if prior is not None and reason == ci_decision.UNCONFIRMED_COPY else reason
                await repo.add_item(s, key=key, kind="ci", decision=decision, reason=stored_reason,
                                    task_ids=tasks, now=now, data=data,
                                    source_key=prior.key if legacy_alias and prior is not None else None)
        bound = not dry and await repo.bind_attempt(
            s, event_id, key, decision, reason, tasks, now,
        )
        await repo.set_cursor(s, CONSUMER, event_id, now)
    eligible = (decision in ci_decision.LINKED or reason in (ci_rules.SUCCEEDED, ci_rules.SUPERSEDED)
                or decision == "ignored" and reason in ci_decision.NO_OWNER_ACTION)
    return "duplicate" if duplicate else decision, bool(bound and eligible)


async def _advance(event_id: int) -> None:
    async with get_session() as s:
        await repo.set_cursor(s, CONSUMER, event_id, utc_naive_now())


async def _recheck_branch(http: httpx.AsyncClient, key: str) -> None:
    """Repair only a verified green orphan, including its receipts; never issue work again."""
    parts = ci_rules.parse_key(key)
    if parts is None:
        return
    name, run_id, attempt, sha = parts
    run = await ci_github.fetch_run(http, name, run_id, attempt)
    if sha is not None and run.head_sha != sha:
        return
    reason = ci_rules.SUCCEEDED
    proof = ci_mark_proof.for_run(run, run, reason)
    prs = run.pr_numbers or await ci_github.prs_of_run(http, run)
    jobs: tuple[str, ...] = ()
    if proof is None:
        green = await ci_github.latest_on_branch(http, run, completed=False)
        if green is None:
            return
        reason = ci_rules.SUPERSEDED
        proof = ci_mark_proof.for_run(run, green, reason)
        if proof is None:
            return
        source_jobs = await ci_github.attempt_jobs(http, run)
        if not await _replacement(http, run, green, prs, source_jobs):
            return
        jobs, _ = source_jobs.summary()
    if name not in trust.office_repos():
        return
    now = utc_naive_now()
    async with get_session() as s:
        item = await repo.seen(s, key, locked=True)
        if (item is None or item.kind != "ci" or item.decision != "ignored" or item.reason != "branch_without_card"
                or item.task_ids):
            return
        # Historic routing only finds the original development card, including a shipped one.
        _, tasks, _ = await _route(s, Verified(run, prs, ci_rules.SUPERSEDED, jobs), key, now, False)
        item.reason, item.task_ids = reason, tasks
        item.data = {ci_decision.FACTS: ci_decision.evidence(run, prs, jobs), **proof}
        await repo._repair_green_receipts(s, key, reason, tasks)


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
            key = f"ci-unverified:{ci.repo}:{ci.run_id}:{ci.attempt or 0}" if verified is None else \
                ci_rules.ci_key(verified.run)
            decision, callback = await _record(event_id, key, verified,
                                               "run_unavailable" if verified is None else None,
                                               dry=current == "dry")
            done[decision] = done.get(decision, 0) + 1
            if on_bound and callback:
                on_bound(event_id)
        if on_bound and current == "on" and not done.get("stopped"):
            await ci_pending_green.recheck(http, branch_recheck=_recheck_branch)
    return {"mode": current, **done}
