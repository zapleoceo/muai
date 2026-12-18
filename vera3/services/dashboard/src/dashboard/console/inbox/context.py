"""Контекст для различения поручения, продолжения, ответа и фонового уведомления."""
from __future__ import annotations

import re
from datetime import timedelta

from vera_shared.redact_view import redact_view
from vera_shared.telegram_peer import marked_chat_id

from dashboard.console.areas import load_rules
from dashboard.console.inbox import markers, repo
from dashboard.console.inbox.policy import Row, preview, visible, work


def thread(row: Row) -> tuple:
    m = row["meta"] or {}
    if row["source"] == "telegram":
        peer = marked_chat_id(m)
        return ("telegram", row["account"], peer) if peer is not None else ("unknown", row["id"])
    key = next((m.get(k) for k in ("chat_id", "thread_id", "meeting_id", "session_id", "subject")
                if m.get(k)), row["id"])
    return row["source"], row["account"], str(key)


def brief(value: object) -> str:
    """В общей карточке оставляем описание действия без контактов и реквизитов."""
    if not isinstance(value, str):
        return ""
    value = " ".join(redact_view(value).split())[:180]
    if re.search(r"@|https?[:/]|www\.|\d(?:[ .-]?\d){5}|[A-Za-z0-9_-]{26}|[«»<>]", value, re.I):
        return ""
    return value


def _reply_parent(row: Row, group: list[Row], rows: list[Row], chats: set[str]) -> int | None:
    meta = row["meta"] or {}
    reply = meta.get("reply_to_msg_id")
    if type(reply) is not int or reply <= 0 or meta.get("external_reply"):
        return None
    # neighbours исключает всю текущую пачку. Сопоставляем номера сообщений
    # только в пределах источника, аккаунта и того же диалога.
    key = thread(row)
    candidates = list(group)
    if row["source"] in ("telegram", "vera_chat"):
        candidates.extend(e for e in rows if thread(e) == key and not work(e, chats))
    parents = set()
    for event in candidates:
        other = event["meta"] or {}
        mid = other.get("msg_id")
        if type(mid) is not int or mid != reply or event["id"] == row["id"]:
            continue
        if event["source"] == "vera_chat" and not visible(event):
            continue
        parents.add(event["id"])
    return parents.pop() if len(parents) == 1 else None


async def packet(rows: list[Row]) -> tuple[dict, dict[int, str]]:
    chats = await repo.work_chats()
    nearby = [r for r in await repo.neighbours(rows) if not work(r, chats)
              and (r["source"] != "vera_chat" or visible(r))]
    threads, inputs, links = {}, [], {}
    for row in rows:
        key, m = thread(row), row["meta"] or {}
        dialog = threads.setdefault(key, len(threads))
        current = row["at"]
        group = [e for e in nearby if thread(e) == key]
        close = sorted(group, key=lambda e: abs(current - e["at"]))
        context = []
        for e in close[:5]:
            meta = e["meta"] or {}
            owner = e["source"] == "vera_chat" or meta.get("author_role") == "self" or meta.get("direction") == "sent"
            context.append({"at": e["at"].isoformat(), "owner": owner, "text": preview(e)[1][:150]})
        for e in group:
            ticket = (e["receipt"] or {}).get("task_id")
            if ticket and abs(current - e["at"]) <= timedelta(days=7):
                links[e["id"]] = ticket
        title, body = preview(row)
        parent = _reply_parent(row, group, rows, chats)
        inputs.append({"id": row["id"], "channel": row["source"], "project": row["project"], "reply_to": parent,
                       "signals": [{"type": s.get("type"), "date": s.get("date")}
                                   for s in (row["triage"] or {}).get("signals") or [] if isinstance(s, dict)][:5],
                       "refs": sorted(markers.references(row))[:5],
                       "at": current.isoformat(), "dialog": dialog, "kind": m.get("chat_type"),
                       "group": m.get("is_group") or m.get("is_channel") or m.get("is_supergroup"),
                       "participant": m.get("owner_participates"), "nature": row["nature"],
                       "summary": title, "excerpt": body[:520], "context": context})
    previous = [{"id": e["id"], "dialog": threads[thread(e)], "summary": preview(e)[0],
                 "refs": sorted(markers.references(e))[:5]}
                for e in nearby if e["id"] in links and thread(e) in threads][:60]
    rules = load_rules()
    office = {key: value for key, value in (await repo.outstanding()).items()
              if not rules.is_work_project(key.split("-")[0])}
    return {"inputs": inputs, "previous": previous, "office": office}, links
