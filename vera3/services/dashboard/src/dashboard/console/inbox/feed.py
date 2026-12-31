"""Одна временная шкала. Курсор (UTC, ключ) переживает новые события и одинаковые секунды."""
from __future__ import annotations

import asyncio
import logging
import re
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta
from functools import partial

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import owner_actions
from vera_shared.inbox.alarm import undelivered_alarms
from vera_shared.inbox.media_source import display
from vera_shared.inbox.read_policy import (
    CHANNELS,
    SYSTEM,
    VERA,
    VERANDA_REASON,
    Row,
    channel,
    classify,
    describe_preview,
    skip_outcome,
    veranda_mail,
    visible,
    work,
)
from vera_shared.inbox.runtime_rapid import ci
from vera_shared.office.batch_stages import NOT_STARTED
from vera_shared.office.intake_common import office_room
from vera_shared.pult_bridge import VIA_MCP
from vera_shared.redact_view import redact_view
from vera_shared.room.attention import WAITING, attention
from vera_shared.room.task_status import DONE
from vera_shared.timeutil import utc_naive_now

from dashboard import tasks_repo, tasks_service
from dashboard.console.areas import AreaRules, area_of, load_rules
from dashboard.console.contracts import BatchStage, QueueItem
from dashboard.console.financier.event_queue import event_results
from dashboard.console.inbox import (
    clarifications,
    finance_rows,
    marks,
    recovery,
    reply_resolution,
)
from dashboard.console.inbox.problem_details import dependency_problem, explain_problems
from dashboard.console.inbox.sources import tiles
from dashboard.console.project_filter import DisplayScope, display_scope
from dashboard.console.queue_view import queue_item
from dashboard.console.repo import prior_claims
from dashboard.console.studio_team import state as st
from dashboard.console.waits import item_stages
from dashboard.office_voice_delivery import VOICE_STATUS_TEXT
from dashboard.tasks_service import TaskItem, load_tabs

log = logging.getLogger(__name__)
PAGE = 30
STUCK = {"blocked", "stale_progress", "lease_expired"}
DECISIONS = ("pending", "action", "memory", "noise", "work")


TASK_FILTERS = ("open", "unclaimed", "working", "waiting", "stuck")
UNDECIDED = "undecided"
BACKLOG_LIMIT = 500


def security_view(receipt: Row | None) -> Row:
    """Пометка тревоги для строки ленты: только факты, без аккаунта и параметров письма."""
    found = (receipt or {}).get("security")
    if not isinstance(found, dict):
        return {}
    return {"security": {"system": found.get("system"), "action": found.get("action"),
                         "hint": bool(found.get("hint")), "expected": False}}  # закрытие — из журнала, close_expected


async def close_expected(items: list) -> None:
    """«Закрыто владельцем» читается из журнала owner_actions — единственного источника истины.

    Документ решения может быть перезаписан повторным разбором или недописан после сбоя; журнал
    пишется в одной транзакции с закрытием письма. Нет журнала (092 не накатана) — признак не ставится.
    """
    marked = {int(m["id"]): m for m in items if m.get("security") and str(m["id"]).isdigit()}
    if not marked:
        return
    try:
        closed = await owner_actions.expected_events(list(marked))
    except SQLAlchemyError:
        return
    for ident in closed & marked.keys():
        marked[ident]["security"]["expected"] = True


def _group(state: str, delivery: bool) -> str:
    if state in STUCK:
        return "stuck"
    if delivery or state in {"unassigned", "open", "handoff_pending"}:
        return "unclaimed"
    if state in {"waiting", "needs_owner", "paused"}:
        return "waiting"
    return "working"


def _key(item: Row) -> str:
    return f"{item['at']}|{item['id']}"


def _number(text: str) -> int | None:
    found = re.fullmatch(r"(?:№\s*|#|vera-inbox-)?([1-9][0-9]{0,18})", text)
    value = int(found[1]) if found else 0
    return value if 0 < value < 2**63 else None


def _origin(row: Row, party: str) -> Row:
    meta = row["meta"] or {}
    url = None
    if row["source"] == "telegram":
        username = str(meta.get("chat_username") or "")
        message = str(meta.get("msg_id") or "")
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", username) and re.fullmatch(r"[1-9][0-9]{0,18}", message):
            url = f"https://t.me/{username}/{message}"
    return {"channel": channel(row["source"]), "party": display(party), "url": url, "at": _iso(row["at"])}


def _display_project(row: Row, label: str) -> str | None:
    return "veranda" if label != "work" and veranda_mail(row) else row["project"]


def _in_page(row: Row, before: str, scanned: str | None, oldest: bool) -> bool:
    key = _key(row)
    if oldest:
        return (not before or key > before) and (not scanned or key < scanned)
    return (not before or key < before) and (not scanned or key > scanned)


def _iso(at: datetime) -> str:
    return at.isoformat(timespec="microseconds") + "Z"


def _cursor(before: str) -> tuple[datetime, int] | None:
    if not before:
        return None
    try:
        date, ident = before.split("|", 1)
        at = datetime.strptime(date, "%Y-%m-%dT%H:%M:%S.%fZ")
        num = int(ident) if ident.isdecimal() else 2**63 - 1
        if num > 2**63 - 1:
            raise ValueError
        return at, num
    except ValueError as exc:
        raise HTTPException(422, "Неверная граница страницы") from exc


def _summary(raw: TaskItem, now: datetime, rules: AreaRules, tab: str,
             batch: BatchStage | None = None) -> tuple[QueueItem, dict]:
    row = raw.row
    item = queue_item(raw, now, rules)
    key = item.task_id
    delivery = bool(tab != "done" and item.holder and item.holder.agent == "vera"
                    and not item.holder.session)
    holder = (item.holder.session or item.holder.agent) if item.holder and not delivery else None
    group = _group(item.state, delivery) if tab != "done" else None
    if group and (item.owner_signal or (not delivery and item.waiting_until and item.waiting_until > now)):
        group = "waiting"
    elif group and item.state == "answered" and not holder:
        group = "unclaimed"
    state, label = item.state, item.state_label
    wait = redact_view(row.waiting_reason) if row.waiting_reason and not delivery else None
    if batch and batch.stage in NOT_STARTED and not batch.overdue and state in ("in_progress", "stale_progress"):
        group, state, label = "waiting", "waiting", "выдана, не начата"
        wait = "Выдана вместе с другими, начало работы ещё не подтверждено"
    checkpoint = row.waiting_until if delivery or item.state == "waiting" else row.next_checkpoint_at
    task = {"task_id": key, "room": item.room, "title": item.title,
            "owner_signal": item.owner_signal,
            "snoozed_until": _iso(item.snoozed_until) if item.snoozed_until else None,
            "next_checkpoint_at": _iso(item.next_checkpoint_at) if item.next_checkpoint_at else None,
            "holder": holder, "delivery": delivery, "group": group,
            "next": item.next_step, "progress": item.progress_text,
            "wait": wait,
            "checkpoint": _iso(checkpoint) if checkpoint else None,
            "waiting_until": _iso(item.waiting_until) if item.waiting_until else None,
            "wait_elapsed": item.wait_elapsed,
            "handoff": bool(row.pending_handoff_to),
            "state": state, "state_label": label, "attention_reason": item.wait_obstacle or item.attention_reason,
            "responsible": item.responsible, "progress_at": _iso(raw.row.last_progress_at)
            if raw.row.last_progress_at else None}
    return item, task


def _count_card(row, now: datetime, rules: AreaRules, scope: DisplayScope, count: Counter,
                last: dict, cards: bool) -> bool:
    if area_of(row, rules) == "work":
        if scope.matches(row.project, work=True):
            count["restricted"] += 1
        return False
    if scope.matches(row.project) and not row.task_id.startswith("vera-inbox-"):
        last["office"] = max(row.created_at, last.get("office", row.created_at))
        if row.created_at >= now - timedelta(days=1):
            count["office"] += 1
            count["action"] += cards
    return True


async def _undecided_tabs(now: datetime, scope: DisplayScope, rules: AreaRules, count: Counter, last: dict, cards: bool):
    async with get_session() as db:
        rows = await tasks_repo.inbox_rows(db, archive_filter=scope.predicate(RoomTaskRow.project))
        active = [r[0] for r in rows if r[0] is not None]
        closed = [r for r in rows if r[0] is None]
        pending = await tasks_service.pending_deliveries(db, closed, now)
        checked = {(r.room, r.task_id): r for r in closed if (r.room, r.task_id) in pending}
        deliveries = []
        for task in await tasks_repo.tasks_by_keys(db, list(pending)):
            prior = checked[task.room, task.task_id]
            if (task.status != DONE or task.created_by != prior.created_by or task.project != prior.project
                    or task.refs != prior.refs or task.paths != prior.paths):
                # Recheck delivery on the current card. The previous phase may belong to a different route.
                active.append(task)
            else:
                phase = pending[task.room, task.task_id]
                state = replace(attention(task, now), state=WAITING, label_ru=VOICE_STATUS_TEXT[phase])
                deliveries.append(TaskItem(task, state, phase))
        items = await tasks_service._items(db, active, now)
    cutoff = now - timedelta(days=1)
    for row in closed:
        if (row.room, row.task_id) in pending:
            continue
        # Closed rows here can affect only the restricted flag, daily counts and latest timestamp.
        # Archive order is by update, not creation. A newer creation still needs classification.
        if count["restricted"] and (row.task_id.startswith("vera-inbox-") or
                                    (row.created_at < cutoff and row.created_at <= last.get("office", datetime.min))):
            continue
        _count_card(row, now, rules, scope, count, last, cards)
    return tasks_service.split_tabs(items + deliveries)


async def _office(now: datetime, count: Counter, last: dict, scope: DisplayScope, *,
                  include_archive: bool, link_messages: bool, cards: bool = True,
                  undecided_only: bool = False) -> tuple[list, dict]:
    rules = load_rules()
    tabs = (await _undecided_tabs(now, scope, rules, count, last, cards) if undecided_only else
            await load_tabs(now, archive_filter=scope.predicate(RoomTaskRow.project)))
    stages = await item_stages([*tabs["me"], *tabs["work"]], now)
    created = [raw.row.created_at for tab in ("me", "work", "done") for raw in tabs[tab]]
    # Уточнения старше самой старой карточки ленты ни к одной строке не относятся. Сутки запаса:
    # created_at ставит сервер базы, body.at — процесс бота (UTC).
    since = min(created) - timedelta(days=1) if created and all(created) else None
    decisions = {} if undecided_only else await repo.direct_decisions(since=since)
    rows, lookup, problems, free = [], {}, {}, {}
    room = office_room()
    for tab in ("me", "work", "done"):
        for raw in tabs[tab]:
            row = raw.row
            key = row.task_id
            if not _count_card(row, now, rules, scope, count, last, cards):
                continue
            if tab == "done" and not include_archive:
                # Resolve only closed tasks linked from the actual message page, after pagination.
                if link_messages and row.room == room:
                    lookup[key] = partial(_summary, raw, now, rules, tab)
                continue
            item, task = _summary(raw, now, rules, tab, stages.get((row.room, key)))
            group = task["group"]
            if item.owner_signal:
                task["checkpoint"] = None
            if group == "unclaimed":
                free[item.room, key] = task
            if group == "stuck":
                if raw.attention.dependency_blocked:
                    task["problem"] = dependency_problem(task)
                else:
                    problems[item.room, key] = (task, item.state_since)
            if item.room == room:
                lookup[key] = task
            if not scope.matches(item.project):
                continue
            if tab != "done":
                count["open"] += 1
                count[group] += 1
            at = raw.row.created_at
            if key.startswith("vera-inbox-") and item.state == "cancelled":
                continue
            number = _number(key.removeprefix("vera-inbox-")) if key.startswith("vera-inbox-") else None
            rows.append({"id": f"office:{item.room}:{key}", "at": _iso(at), "source": "office",
                         "event_number": str(number) if number is not None else None,
                         "title": item.title, "text": item.progress_text or item.next_step or "",
                         "decision": "action", "importance": None, "project": item.project,
                         "topics": [], "context": [], "reason": decisions.get(key, item.state_label),
                         "memory": "Ход работы сохранён в карточке Офиса", "task": task, "can_create": False})
    for ref in await prior_claims(list(free)):
        free[ref]["returned"] = True
    await explain_problems(problems)
    return rows, lookup


async def _undecided(scope: DisplayScope, chats: set[str], asked: set[int],
                     rules: AreaRules) -> tuple[list[int], bool, set[int]]:
    """Единый отбор «Ждут решения»: по нему считается счётчик и выводятся строки. Флаг: предел отбора превышен."""
    unfinished, backlog_cut = await recovery.unfinished_ids(BACKLOG_LIMIT)
    ids, processing, marks_cut = await marks.undecided_ids(asked | unfinished)
    more = backlog_cut or marks_cut
    if not ids:
        return [], more, set()
    found = []
    pending = set()
    for row in await repo.events(ids=sorted(ids), sources=CHANNELS + SYSTEM, scope=scope, text=False):
        if (not visible(row) or work(row, chats) or (row["receipt"] or {}).get("task_id")
                or not scope.matches(_display_project(row, ""))):
            continue
        # История и служебные события решений не ждут, пока по ним нет вопроса владельцу.
        if row["id"] not in asked and (row["source"] in SYSTEM or skip_outcome(row, chats)):
            continue
        found.append(row["id"])
        if row["id"] not in asked and (classify(row, chats, rules)[0] == "pending"
                                       or not row["receipt"] and (row["id"] in processing or row["id"] in unfinished)):
            pending.add(row["id"])
    linked = await repo.existing(found)
    _, _, cards = await repo.details([], [f"vera-inbox-{ident}" for ident in found])
    taken = {key for key, card in cards.items() if card["state"] != "cancelled"}
    accepted = [ident for ident in found if ident not in linked and f"vera-inbox-{ident}" not in taken]
    return accepted, more, pending.intersection(accepted)


async def _selected(scope: DisplayScope, chats: set[str], rules: AreaRules) -> tuple[list, list[int], bool, set[int]]:
    """Вопросы владельцу и отбор «Ждут решения» вместе с ними."""
    questions = await clarifications.pending(scope, chats)
    return questions, *await _undecided(scope, chats, {int(q["event_id"]) for q in questions}, rules)


def _undecided_counts(undecided: list[int], pending: set[int]) -> dict[str, int]:
    return {UNDECIDED: len(undecided), "pending_undecided": len(pending),
            "waiting_decision": len(undecided) - len(pending)}


def _mark_kinds(items: list, pending: set[int]) -> None:
    for item in items:
        item["undecided_kind"] = "pending" if int(item["event_number"]) in pending else "waiting"


BRIEF = ("event_number", "title", "source", "at", "undecided_kind")


async def undecided_brief() -> Row:
    """Счётчики «Ждут решения» и короткий список для стола: те же, что у полной страницы, без карточек, каналов и суток."""
    with repo.shared_refs():
        scope, chats, sla = await asyncio.gather(display_scope("", ""), repo.work_chats(), marks.sla_summary())
        _, undecided, more, pending = await _selected(scope, chats, load_rules())
        items, _ = await _messages("", UNDECIDED, "", "", chats, scope=scope, ids=undecided)
    _mark_kinds(items, pending)
    items.sort(key=_key, reverse=True)
    return {"counts": _undecided_counts(undecided, pending), "undecided_more": more, "sla": sla,
            "items": [{key: item[key] for key in BRIEF} for item in items[:PAGE]]}


async def _messages(source: str, decision: str, q: str, before: str, chats: set[str],
                    wa: str | None = None, reaction: str = "", waiting: bool = False, *,
                    oldest: bool = False, scope: DisplayScope, tg: str | None = None,
                    ids: list[int] | None = None) -> tuple[list, str | None]:
    bound = _cursor(before)
    if source == "office" or decision in ("unclaimed", "stuck") or ids == []:
        return [], None
    streams = {"vera": VERA, "system": SYSTEM}.get(source, (source,) if source else CHANNELS + SYSTEM)
    history = decision in ("history", UNDECIDED)
    out = []
    ident = _number(q)
    start = (bound[0] if bound and not oldest else utc_naive_now()) - timedelta(days=7)
    for _ in range(4):
        page = await repo.events(since=None if history or ident else start, before=bound, sources=streams,
                                 term="" if ident else q, ident=ident, ids=ids, limit=175,
                                 pending_only=decision == "pending", wa=wa, oldest=oldest, scope=scope, tg=tg)
        found = await marks.marks([r["id"] for r in page]) if (reaction or waiting) else {}
        for row in page:
            bound = (row["at"], row["id"])
            if not visible(row):
                continue
            project_mail = veranda_mail(row)
            if not marks.matches_filters(_mark(found.get(row["id"]), project_mail), reaction, waiting):
                continue
            label, reason = classify(row, chats)
            if not scope.matches(_display_project(row, label), work=label == "work"):
                continue
            if project_mail and label != "work" and (row["receipt"] or {}).get("reaction") in ("finance", "payment_notice"):
                label, reason = "memory", VERANDA_REASON
            if decision and not history and decision != label:
                continue
            title, body, party = await asyncio.to_thread(describe_preview, row)
            topics = (row["triage"] or {}).get("topics") or []
            out.append({"id": f"{row['id']:019}", "at": _iso(row["at"]), "source": channel(row["source"]),
                        "event_number": str(row["id"]), "origin": _origin(row, party),
                        **({"account_label": display(str((row["meta"] or {}).get(row["source"] + "_label")
                                                         or "Основной")[:40])}
                           if row["source"] in {"telegram", "whatsapp"} else {}),
                        "title": display(title), "text": display(body), "decision": label, "importance": row["importance"],
                        "project": "veranda" if project_mail and label != "work" else row["project"],
                        "_project_mail": project_mail, "topics": [redact_view(t) for t in topics if isinstance(t, str)],
                        "reason": reason, "review": bool((row["receipt"] or {}).get("review")),
                        "ci_notice": row["source"] in SYSTEM or ci.ci_notice(row),
                        "key": (row["receipt"] or {}).get("task_id") or f"vera-inbox-{row['id']}",
                        **({"reply_revision": revision} if not VIA_MCP.get()
                           and label == "memory" and (revision := reply_resolution.candidate(row)) else {}),
                        **security_view(row["receipt"])})
            if len(out) > PAGE:
                return out, None
        if len(page) < 175:
            # Ограничиваем и редкие фильтры, иначе поиск одного статуса читает весь архив.
            if not history and not oldest and not ident and await repo.earlier(start):
                return out, f"{_iso(start)}|0000000000000000000"
            return out, None
    return out, f"{_iso(bound[0])}|{bound[1]:019}"


def _mark(mark: Row | None, project_mail: bool) -> Row | None:
    if not mark or not project_mail:
        return mark
    return {**mark, "tx_id": None,
            "reaction": "no_action" if mark["reaction"] == "to_finance" else mark["reaction"]}


async def _enrich(items: list, lookup: dict) -> None:
    messages = [m for m in items if m["source"] not in ("office", "finance")]
    if not messages:
        return
    ids = [int(m["id"]) for m in messages]
    linked = await repo.existing(ids)
    for m in messages:
        m["key"] = linked.get(int(m["id"]), m["key"])
    indexed, context, tasks = await repo.details(ids, [m["key"] for m in messages])
    found = await marks.marks(ids)
    results = await event_results([i for i, mark in found.items() if mark.get("reaction") == "to_finance"])
    for m, ident in zip(messages, ids, strict=True):
        key = m.pop("key")
        m["id"] = str(ident)
        m["context"] = context.get(ident, [])
        mark = _mark(found.get(ident), m.pop("_project_mail", False))
        if mark and mark.get("reaction") == "to_finance" and ident in results:
            m["reason"] = results[ident]
        m["mark"] = mark
        m["waits"] = marks.waits_for_owner(mark)
        m["memory"] = "Сохранено в Вере" + (" · есть поисковый индекс" if ident in indexed else "")
        if callable(lookup.get(key)):
            _, lookup[key] = lookup[key]()
        m["task"] = lookup.get(key) or tasks.get(key)
        if m["decision"] == "work" or (m["task"] and m["task"]["state"] == "cancelled" and m["decision"] != "action"):
            m["task"] = None
        if m["task"]:
            m["decision"] = "action"
        m["can_create"] = (not m.pop("ci_notice") and key not in tasks and not m["task"]
                           and m["decision"] not in ("work", "pending"))


async def _alarms(now: datetime) -> list[Row]:
    """Тревоги, не дошедшие в Telegram. Сбой их чтения ленту не закрывает."""
    try:
        return [{"event_id": str(alarm.event_id), "title": alarm.title, "may_have_come": alarm.may_have_come}
                for alarm in await undelivered_alarms(now)]
    except Exception as exc:
        log.warning("undelivered alarms not read: %s", type(exc).__name__)
        return []


async def inbox(source: str, decision: str, q: str, before: str, owner: str = "",
                wa: str | None = None, reaction: str = "", waiting: bool = False, *,
                oldest: bool = False, project: str = "", tg: str | None = None, area: str = "",
                cards: bool = True) -> Row:
    """`cards=False` убирает карточки Офиса из ленты и её счётчиков: их место на доске «Задачи»."""
    with repo.shared_refs():
        return await _feed(source, decision, q, before, owner, wa, reaction, waiting, oldest=oldest,
                           project=project, tg=tg, area=area, cards=cards)


async def _feed(source: str, decision: str, q: str, before: str, owner: str,
                wa: str | None, reaction: str, waiting: bool, *,
                oldest: bool, project: str, tg: str | None, area: str, cards: bool) -> Row:
    scope = await display_scope(area, project)
    now = utc_naive_now()
    chats = await repo.work_chats()
    counts = Counter(dict.fromkeys((*DECISIONS, *TASK_FILTERS), 0))
    last = {}
    projects = set()
    rules = load_rules()
    include_archive = cards and source in ("", "office") and decision in ("", "action") and not (reaction or waiting)
    # Independent reads, each with its own short-lived session. Never share a session between tasks.
    daily, (office, lookup) = await asyncio.gather(
        repo.events(since=now - timedelta(days=1), sources=CHANNELS + SYSTEM, text=False),
        _office(now, counts, last, scope, include_archive=include_archive,
                link_messages=decision not in (*TASK_FILTERS, UNDECIDED), cards=cards, undecided_only=decision == UNDECIDED),
    )
    for row in daily:
        if visible(row):
            label = classify(row, chats, rules)[0]
            shown_project = _display_project(row, label)
            projects.add(shown_project or "-")
            if not scope.matches(shown_project, work=label == "work"):
                continue
            name = channel(row["source"])
            last.setdefault(name, row["at"])
            counts[name] += 1
            counts[label] += 1
    del daily
    owners = Counter(m["task"]["holder"] or m["task"]["responsible"] or ""
                     for m in office if m["task"]["group"] and decision in ("open", m["task"]["group"]))
    projects.update(row["project"] or "-" for row in office if row["task"]["group"])
    if project:
        projects.add(project)
    ident = _number(q)
    original_matches: set[str] = set()
    if decision in TASK_FILTERS and q and not ident:
        ids = [int(row["event_number"]) for row in office
               if row["task"]["group"] and row["event_number"]]
        if ids:
            originals = await repo.events(ids=ids, term=q, sources=CHANNELS + SYSTEM)
            original_matches = {str(row["id"]) for row in originals if visible(row)}
    questions, undecided, undecided_more, pending_ids = await _selected(scope, chats, rules)
    counts.update(_undecided_counts(undecided, pending_ids))
    items, scanned = ([], None) if decision in TASK_FILTERS else await _messages(
        source, decision, q, before, chats, wa, reaction, waiting, oldest=oldest, scope=scope, tg=tg,
        ids=undecided if decision == UNDECIDED else None)
    if decision == UNDECIDED:
        _mark_kinds(items, pending_ids)
    await close_expected(items)
    if (source in ("", "office") and decision in (("", "action", *TASK_FILTERS) if cards else TASK_FILTERS)
            and not (reaction or waiting)):
        for m in office:
            task = m["task"]
            if decision in TASK_FILTERS:
                if not task["group"] or decision not in ("open", task["group"]):
                    continue
                if owner and owner != (task["holder"] or task["responsible"] or "-"):
                    continue
            if not source and decision in ("", "action") and task["task_id"].startswith("vera-inbox-"):
                continue
            info = task.get("problem") or {}
            evidence = " ".join(info.get(k) or "" for k in ("actor", "reason", "executor"))
            matches = (m["event_number"] == str(ident) if ident else
                       m["event_number"] in original_matches or q.casefold() in f'{m["title"]} {m["text"]} {evidence}'.casefold())
            if matches and _in_page(m, before, scanned, oldest):
                items.append(m)
    money = [m for m in await finance_rows.rows(source, decision, q) if decision not in TASK_FILTERS] if not owner else []
    for m in money:  # как строки Офиса: в границах страницы и просмотренного окна, чтобы курсор считался по всем
        mark = m["mark"]
        if not scope.matches(m["project"]):
            continue
        if (not ident and _in_page(m, before, scanned, oldest)
                and marks.matches_filters(mark, reaction, waiting)):
            m["waits"] = marks.waits_for_owner(mark)
            items.append(m)
        if m["at"] >= _iso(now - timedelta(days=1)):
            moment = datetime.fromisoformat(m["at"].removesuffix("Z"))
            last["finance"] = max(last.get("finance", moment), moment)
            counts["finance"] += 1
    items.sort(key=_key, reverse=not oldest)
    cursor = _key(items[PAGE - 1]) if len(items) > PAGE else scanned
    items = items[:PAGE]
    await _enrich(items, lookup)
    del lookup
    linked = {int(m["event_number"]): m for m in items if m["source"] == "office" and m["event_number"]}
    if linked:
        for raw in await repo.events(ids=list(linked), sources=CHANNELS + SYSTEM):
            if visible(raw):
                party = describe_preview(raw)[2]
                linked[raw["id"]]["origin"] = _origin(raw, party)
    pending = {question["event_id"]: question for question in questions}
    instead = await clarifications.by_agents([m["event_number"] for m in items if m.get("event_number")])
    for item in items:
        if item.get("event_number") in instead:
            item["agent_answer"] = instead[item["event_number"]]
        if item.get("event_number") in pending:
            item["clarification"] = pending[item["event_number"]]
            item["can_create"] = False
            item["waits"] = True
    config = await st.find("inbox", "config") or {}
    sources, sla = await asyncio.gather(tiles(last, counts), marks.sla_summary())
    if "finance" in last:
        sources.append({"id": "finance", "title": "Финансы", "connected": True, "detail": "Операции Mono и Bybit личного контура",
                        "last_at": last["finance"].isoformat() + "Z", "count_24h": counts["finance"]})
    return {"restricted_work": bool(counts["restricted"]), "clarifications": questions,
            "alarms": await _alarms(now),
            "items": items, "next": cursor, "owners": dict(owners), "sources": sources, "projects": sorted(projects),
            "counts": {k: counts[k] for k in (*DECISIONS, *TASK_FILTERS, UNDECIDED, "pending_undecided", "waiting_decision")},
            "undecided_more": undecided_more, "sla": sla,
            "automation": {"enabled": bool(config.get("enabled")),
                           "detail": config.get("detail", "Автопостановка выключена")}}
