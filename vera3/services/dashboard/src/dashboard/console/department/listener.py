"""Local department subscriptions, independent of Room consumers and the Studio scheduler."""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.ingest_policy import (
    is_ignored_chat,
    is_ignored_sender,
    is_ignored_slack_channel,
)
from vera_shared.redact_view import redact_tree, redact_view

from dashboard.console.department import listener_repo as repo
from dashboard.console.department import store
from dashboard.console.studio_team import state as st

BATCH = 32
Pair = tuple[str, str]
Accept = Callable[[str, str, str, st.Row], Awaitable[Any]]
_KINDS = {
    "office": ("created", "claimed", "progress", "blocked", "unblocked", "question", "answered",
               "done", "cancelled", "lease_expired", "ci_failed"),
    "vera": ("telegram", "gmail", "whatsapp", "zalo", "slack", "instagram", "trello", "voice"),
    "broker": ("usage",),
}


def events() -> dict[str, list[str]]:
    return {source: list(kinds) for source, kinds in _KINDS.items()}


def _key(source: str, kind: str) -> str:
    if kind not in _KINDS.get(source, ()):
        raise ValueError("Неизвестное событие отдела")
    return f"{source}:{kind}"


async def prepare(source: str, kind: str) -> None:
    """Call on the transition from no enabled rules to one, inside the rule transaction."""
    key = _key(source, kind)
    async with st.atomic(), get_session() as s:
        await store.save_cursor(key, {"last": await repo.head(s, source)})


def _payload(source: str, kind: str, row: st.Row) -> st.Row | None:
    body = {k: v.isoformat() if isinstance(v, datetime) else v for k, v in row.items() if k != "id"}
    if source == "vera":
        body["event_id"] = row["id"]  # vera.event opens the full text
        sender, chat, title, channel, channel_kind = (
            str(body.pop(k) or "") for k in
            ("sender_username", "chat_username", "chat_title", "channel_name", "channel_kind"))
        if kind == "telegram" and (is_ignored_sender(sender) or is_ignored_chat(chat, title)):
            return None
        if kind == "slack" and channel_kind != "im":
            extra = frozenset(x.strip().lower() for x in os.getenv("SLACK_DENY_CHANNELS", "").split(","))
            if is_ignored_slack_channel(channel, extra):
                return None
        body["occurred_at"] += "Z"
    body["at"] += "Z"
    key = "content_text" if source == "vera" else "text"
    if body.get(key) is not None:
        value = redact_view(body[key])
        body[key] = value[:repo.PREVIEW]
        body["content_truncated"] = len(value) > repo.PREVIEW
    return redact_tree(body)


async def _read(pairs: list[Pair], cursors: dict[str, st.Row]) -> list[tuple[datetime, int, Pair, st.Row]]:
    """Freeze each stream's upper id while draining its time-ordered page(s)."""
    entries = []
    heads: dict[str, int] = {}
    writers: dict[str, set[str]] = {}
    async with get_session() as s:
        if s.get_bind().dialect.name == "postgresql":
            await s.connection(execution_options={"isolation_level": "READ COMMITTED"})
        for source, kind in pairs:
            key = _key(source, kind)
            if source not in heads:
                heads[source] = await repo.head(s, source)
            cursor = cursors.setdefault(key, {"last": heads[source]})
            if cursor["last"] >= heads[source] and "high" not in cursor:
                continue
            if "high" not in cursor:
                cursor["high"] = heads[source]
            if "after" not in cursor:
                if source not in writers:
                    writers[source] = await repo.writers(s, source)
                active = writers[source]
                if "wait" in cursor:
                    active = active.intersection(cursor["wait"])
                if active:
                    cursor["wait"] = sorted(active)
                    continue
                cursor.pop("wait", None)
            rows = await repo.page(s, source, kind, cursor, BATCH + 1)
            for row in rows:
                entries.append((row["at"], row["id"], (source, kind), row))
            if not rows:
                cursors[key] = {"last": cursor["high"]}
    return sorted(entries)


async def poll(subscriptions: set[Pair], accept: Accept) -> None:
    """Persist receipts and cursors together. accept must perform local DB work only.

    Studio serializes simultaneous polls across processes. An exception rolls the
    whole batch back. New subscriptions without prepare start at the current head.
    """
    if not subscriptions:
        return
    async with st.atomic():
        current = await store.cursors()
        cursors = {k: v.copy() for k, v in current.items()}
        ordered = await _read(sorted(subscriptions), cursors)
        more = {pair for _, _, pair, _ in ordered[BATCH:]}
        processed = {}
        for at, ident, pair, row in ordered[:BATCH]:
            if (payload := _payload(*pair, row)) is not None:
                await accept(*pair, str(ident), payload)
            processed[pair] = [at.isoformat(), ident]
        for pair, after in processed.items():
            key = _key(*pair)
            if pair in more:
                cursors[key]["after"] = after
            else:
                cursors[key] = {"last": cursors[key]["high"]}
        for key, cursor in cursors.items():
            if cursor != current.get(key):
                await store.save_cursor(key, cursor)
