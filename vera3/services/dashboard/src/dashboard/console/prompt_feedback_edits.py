"""Reads the journal of edits and approvals, and the owner's confirmed expected notifications."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import String, cast, select
from vera_shared.db.models_console import ConsoleStudioItemRow as Doc
from vera_shared.db.models_inbox import InboxItemRow as Item
from vera_shared.db.models_inbox import OwnerActionRow as Action
from vera_shared.office.intake_common import office_room
from vera_shared.room.personal import private_project

from dashboard.console.prompt_feedback import JOURNAL
from dashboard.console.prompt_feedback_rows import ACCEPTED, _row

_EDITS = {
    "common_rule": "Общие правила Входящих", "project_rule": "Правила проекта",
    "agent_rule": "Правила агента", "chat_rule": "Памятка чата", "prompt": "Промпт инструмента",
    "role_prompt": "Промпт должности", "retry": "Владелец запросил повторный разбор",
    "create_task": "Владелец запросил постановку задачи",
    "nightly_accepted": "Владелец принял ночное предложение",
}


async def _notes(db, start, end):
    rows, pending = [], []
    docs = await db.scalars(select(Doc.body).where(
        Doc.kind == JOURNAL, Doc.body["room"].as_string() == office_room(),
        Doc.body["at"].as_string() >= start.isoformat(), Doc.body["at"].as_string() < end.isoformat()))
    for doc in docs:
        kind = doc["kind"]
        if kind not in _EDITS or doc.get("project") in {"sim", "veranda"} or private_project(doc.get("project")):
            continue
        at = datetime.fromisoformat(doc["at"])
        key = "edit-" + doc["id"]
        if kind in {"retry", "create_task"}:
            pending.append((doc["event_id"], key, at, kind, _EDITS[kind]))
            continue
        if kind == ACCEPTED:
            how = "с правкой владельца" if doc.get("edited") else "без изменений"
            row = _row(key, at, kind, doc["project"], doc["agent"], _EDITS[kind],
                       f"{_EDITS[kind]} · {how} · {doc['topics']}".strip(" ·"), "#prompt-proposals")
            if doc["agent"] == "sniffer":
                row["agents"] = ["sniffer"]
            rows.append(row)
            continue
        link = ("#agents-live" if kind in {"prompt", "role_prompt"}
                else "#projects" if kind in {"project_rule", "chat_rule"} else "#inbox")
        action = "Возвращена предыдущая версия" if doc["revert"] else "Ручная правка"
        row = _row(key, at, kind, doc["project"], doc["agent"], _EDITS[kind],
                   f"{action} · {_EDITS[kind]} · {doc['topics']}".strip(" ·"), link)
        if doc["project"] == "sniffer" and kind == "prompt":
            row["agents"] = ["sniffer"]
        rows.append(row)
    expected = await db.execute(select(Action.id, Action.used_event_id, Item.decided_at)
        .join(Item, Item.owner_action_id == Action.id).where(
            Action.source == "owner_retro", Action.confirmed.is_(True), Action.recorded_by == "owner",
            Item.source_kind == "event", Item.source_ref == cast(Action.used_event_id, String),
            Item.decided_at >= start, Item.decided_at < end))
    for ident, event_id, at in expected:
        pending.append((event_id, f"expected-{ident}", at, "expected", "Владелец подтвердил ожидаемое уведомление"))
    return rows, pending
