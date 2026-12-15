"""Контекст для различения поручения, продолжения, ответа и фонового уведомления."""
from __future__ import annotations

import re
from datetime import timedelta

from vera_shared.redact_view import redact_view

from dashboard.console.areas import load_rules
from dashboard.console.inbox import repo
from dashboard.console.inbox.policy import Row, preview, work


def thread(row: Row) -> tuple:
    m = row["meta"] or {}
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


async def packet(rows: list[Row]) -> tuple[dict, dict[int, str]]:
    chats = await repo.work_chats()
    nearby = [r for r in await repo.neighbours(rows) if not work(r, chats)]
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
            owner = meta.get("author_role") == "self" or meta.get("direction") == "sent"
            context.append({"at": e["at"].isoformat(), "owner": owner, "text": preview(e)[1][:150]})
        for e in group:
            ticket = (e["receipt"] or {}).get("task_id")
            if ticket and abs(current - e["at"]) <= timedelta(days=7):
                links[e["id"]] = ticket
        title, body = preview(row)
        inputs.append({"id": row["id"], "channel": row["source"], "project": row["project"],
                       "at": current.isoformat(), "dialog": dialog, "kind": m.get("chat_type"),
                       "group": m.get("is_group") or m.get("is_channel") or m.get("is_supergroup"),
                       "participant": m.get("owner_participates"), "nature": row["nature"],
                       "summary": title, "excerpt": body[:520], "context": context})
    previous = [{"id": e["id"], "dialog": threads[thread(e)], "summary": preview(e)[0]}
                for e in nearby if e["id"] in links and thread(e) in threads][:60]
    rules = load_rules()
    office = {key: value for key, value in (await repo.outstanding()).items()
              if not rules.is_work_project(key.split("-")[0])}
    return {"inputs": inputs, "previous": previous, "office": office}, links
