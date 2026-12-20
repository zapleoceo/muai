"""Одна временная шкала. Курсор (UTC, ключ) переживает новые события и одинаковые секунды."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError
from vera_shared.inbox import owner_actions
from vera_shared.office.intake_common import office_room
from vera_shared.redact_view import redact_view
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import ci, finance_rows, marks, repo
from dashboard.console.inbox.media_source import display
from dashboard.console.inbox.policy import (
    CHANNELS,
    SYSTEM,
    VERA,
    Row,
    channel,
    classify,
    preview,
    visible,
)
from dashboard.console.inbox.sources import tiles
from dashboard.console.queue_view import queue_item
from dashboard.console.studio_team import state as st
from dashboard.tasks_service import load_tabs

PAGE = 30
STUCK = {"blocked", "stale_progress", "lease_expired", "recovery_hold"}
DECISIONS = ("pending", "action", "memory", "noise", "work")


TASK_FILTERS = ("open", "unclaimed", "working", "waiting", "stuck")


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


async def _office(now: datetime, count: Counter, last: dict) -> tuple[list, dict]:
    tabs = await load_tabs(now)
    decisions = await repo.direct_decisions()
    rows, lookup = [], {}
    for tab in ("me", "work", "done"):
        for raw in tabs[tab]:
            item = queue_item(raw, now)
            if item.area == "work":
                continue
            key = item.task_id
            row = raw.row
            delivery = bool(tab != "done" and item.holder and item.holder.agent == "vera"
                            and not item.holder.session)
            holder = (item.holder.session or item.holder.agent) if item.holder and not delivery else None
            group = _group(item.state, delivery) if tab != "done" else None
            checkpoint = row.waiting_until if delivery or item.state == "waiting" else row.next_checkpoint_at
            task = {"task_id": key, "room": item.room, "title": item.title,
                    "holder": holder, "delivery": delivery, "group": group,
                    "next": item.next_step, "progress": item.progress_text,
                    "wait": redact_view(row.waiting_reason) if row.waiting_reason and not delivery else None,
                    "checkpoint": _iso(checkpoint) if checkpoint else None,
                    "handoff": bool(row.pending_handoff_to),
                    "state": item.state, "state_label": item.state_label,
                    "responsible": item.responsible, "progress_at": _iso(raw.row.last_progress_at)
                    if raw.row.last_progress_at else None}
            if item.room == office_room():
                lookup[key] = task
            if tab != "done":
                count["open"] += 1
                count[group] += 1
            at = raw.row.created_at
            if key.startswith("vera-inbox-") and item.state == "cancelled":
                continue
            if not key.startswith("vera-inbox-"):
                last["office"] = max(at, last.get("office", at))
                if at >= now - timedelta(days=1):
                    count["office"] += 1
                    count["action"] += 1
            rows.append({"id": f"office:{item.room}:{key}", "at": _iso(at), "source": "office",
                         "title": item.title, "text": item.progress_text or item.next_step or "",
                         "decision": "action", "importance": None, "project": item.project,
                         "topics": [], "context": [], "reason": decisions.get(key, item.state_label),
                         "memory": "Ход работы сохранён в карточке Офиса", "task": task, "can_create": False})
    return rows, lookup


async def _messages(source: str, decision: str, q: str, before: str, chats: set[str],
                    wa: str | None = None, reaction: str = "", waiting: bool = False) -> tuple[list, str | None]:
    bound = _cursor(before)
    if source == "office" or decision in ("unclaimed", "stuck"):
        return [], None
    streams = {"vera": VERA, "system": SYSTEM}.get(source, (source,) if source else CHANNELS + SYSTEM)
    history = decision == "history"
    out = []
    start = (bound[0] if bound else utc_naive_now()) - timedelta(days=7)
    for _ in range(4):
        page = await repo.events(since=None if history else start, before=bound, sources=streams, term=q, limit=175,
                                 pending_only=decision == "pending", wa=wa)
        found = await marks.marks([r["id"] for r in page]) if (reaction or waiting) else {}
        for row in page:
            bound = (row["at"], row["id"])
            if not visible(row):
                continue
            mark = found.get(row["id"])
            if reaction and (mark or {}).get("reaction") != reaction:
                continue
            if waiting and not marks.waits_for_owner(mark):
                continue
            label, reason = classify(row, chats)
            if decision and not history and decision != label:
                continue
            title, body = preview(row)
            topics = (row["triage"] or {}).get("topics") or []
            out.append({"id": f"{row['id']:019}", "at": _iso(row["at"]), "source": channel(row["source"]),
                        **({"account_label": display(str((row["meta"] or {}).get("whatsapp_label") or "Основной")[:40])}
                           if row["source"] == "whatsapp" else {}),
                        "title": display(title), "text": display(body), "decision": label, "importance": row["importance"],
                        "project": row["project"], "topics": [redact_view(t) for t in topics if isinstance(t, str)],
                        "reason": reason, "review": bool((row["receipt"] or {}).get("review")),
                        "ci_notice": row["source"] in SYSTEM or ci.ci_notice(row),
                        "key": (row["receipt"] or {}).get("task_id") or f"vera-inbox-{row['id']}",
                        **security_view(row["receipt"])})
            if len(out) > PAGE:
                return out, None
        if len(page) < 175:
            # Ограничиваем и редкие фильтры, иначе поиск одного статуса читает весь архив.
            if not history and await repo.earlier(start):
                return out, f"{_iso(start)}|0000000000000000000"
            return out, None
    return out, f"{_iso(bound[0])}|{bound[1]:019}"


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
    for m, ident in zip(messages, ids, strict=True):
        key = m.pop("key")
        m["id"] = str(ident)
        m["context"] = context.get(ident, [])
        mark = found.get(ident)
        m["mark"] = mark
        m["waits"] = marks.waits_for_owner(mark)
        m["memory"] = "Сохранено в Вере" + (" · есть поисковый индекс" if ident in indexed else "")
        m["task"] = lookup.get(key) or tasks.get(key)
        if m["decision"] == "work" or (m["task"] and m["task"]["state"] == "cancelled" and m["decision"] != "action"):
            m["task"] = None
        if m["task"]:
            m["decision"] = "action"
        m["can_create"] = (not m.pop("ci_notice") and key not in tasks and not m["task"]
                           and m["decision"] not in ("work", "pending"))


async def inbox(source: str, decision: str, q: str, before: str, owner: str = "",
                wa: str | None = None, reaction: str = "", waiting: bool = False) -> Row:
    now = utc_naive_now()
    chats = await repo.work_chats()
    counts = Counter(dict.fromkeys((*DECISIONS, *TASK_FILTERS), 0))
    last = {}
    for row in await repo.events(since=now - timedelta(days=1), sources=CHANNELS + SYSTEM):
        if visible(row):
            name = channel(row["source"])
            last.setdefault(name, row["at"])
            counts[name] += 1
            counts[classify(row, chats)[0]] += 1
    office, lookup = await _office(now, counts, last)
    owners = Counter(m["task"]["holder"] or m["task"]["responsible"] or ""
                     for m in office if m["task"]["group"] and decision in ("open", m["task"]["group"]))
    items, scanned = ([], None) if decision in TASK_FILTERS else await _messages(source, decision, q, before, chats, wa, reaction, waiting)
    await close_expected(items)
    if source in ("", "office") and decision in ("", "action", *TASK_FILTERS) and not (reaction or waiting):
        for m in office:
            task = m["task"]
            if decision in TASK_FILTERS:
                if not task["group"] or decision not in ("open", task["group"]):
                    continue
                if owner and owner != (task["holder"] or task["responsible"] or "-"):
                    continue
            if not source and decision in ("", "action") and task["task_id"].startswith("vera-inbox-"):
                continue
            if (not before or _key(m) < before) and (not scanned or _key(m) > scanned) and q.casefold() in (m["title"] + " " + m["text"]).casefold():
                items.append(m)
    money = [m for m in await finance_rows.rows(source, decision, q) if decision not in TASK_FILTERS] if not owner else []
    for m in money:  # как строки Офиса: в границах страницы и просмотренного окна, чтобы курсор считался по всем
        if (not before or _key(m) < before) and (not scanned or _key(m) > scanned):
            items.append(m)
        if m["at"] >= _iso(now - timedelta(days=1)):
            moment = datetime.fromisoformat(m["at"].removesuffix("Z"))
            last["finance"] = max(last.get("finance", moment), moment)
            counts["finance"] += 1
    items.sort(key=_key, reverse=True)
    cursor = _key(items[PAGE - 1]) if len(items) > PAGE else scanned
    items = items[:PAGE]
    await _enrich(items, lookup)
    config = await st.find("inbox", "config") or {}
    sources = await tiles(last, counts)
    if "finance" in last:
        sources.append({"id": "finance", "title": "Финансы", "connected": True, "detail": "Операции Mono и Bybit личного контура",
                        "last_at": last["finance"].isoformat() + "Z", "count_24h": counts["finance"]})
    return {"items": items, "next": cursor, "owners": dict(owners), "sources": sources,
            "counts": {k: counts[k] for k in (*DECISIONS, *TASK_FILTERS)}, "sla": await marks.sla_summary(),
            "automation": {"enabled": bool(config.get("enabled")),
                           "detail": config.get("detail", "Автопостановка выключена")}}
