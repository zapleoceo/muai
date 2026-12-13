"""Vera's reaction to new incoming Telegram messages, by the owner's rules only.

The userbot already stores every message in `events`; this loop reads what arrived after
its cursor and tells the owner in the bot. It never touches Telegram on the owner's
account, so nothing is marked as read, and it never writes to anyone but the owner.
"""
from __future__ import annotations

import asyncio
import importlib
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import timedelta

from aiogram import Bot
from vera_shared.db import react_feed, react_log, react_rules
from vera_shared.db.models import EventRow
from vera_shared.db.react_rules import Rule
from vera_shared.telegram_react import settings
from vera_shared.telegram_react.match import Incoming, incoming_from_event, match
from vera_shared.timeutil import utc_naive_now

from bot_telegram import react_notify

log = logging.getLogger(__name__)
# The bot has no inbound HTTP, and a reaction within seconds is the point of the feature,
# so a short poll of the indexed id range is the trigger.
INTERVAL_S = 5.0
BATCH = 200
NO_DRAFT_HOOK = "notified_no_draft"
DraftHook = Callable[[Bot, int, Incoming, Rule], Awaitable[str]]


def max_age() -> timedelta:
    """Older messages are history (a backfill, a long outage): stored, never reacted to."""
    return timedelta(minutes=int(os.getenv("TELEGRAM_REACT_MAX_AGE_MINUTES", "60")))


async def _notify_instead(bot: Bot, owner_id: int, item: Incoming, rule: Rule) -> str:
    await react_notify.notify(bot, owner_id, item, rule)
    return NO_DRAFT_HOOK


def draft_hook() -> DraftHook:
    """PR-C's react_draft.handle when that module is deployed; a plain notice until then."""
    try:
        return importlib.import_module("bot_telegram.react_draft").handle
    except ImportError:
        return _notify_instead


async def _react(bot: Bot, owner_id: int, event: EventRow, rules: list[Rule],
                 draft: DraftHook) -> str | None:
    item = incoming_from_event(event)
    if item is None or item.at < utc_naive_now() - max_age():
        return None
    rule = match(rules, item)
    if rule is None or rule.action == "none":
        return None
    if rule.action == "digest":
        return react_feed.QUEUED if await react_log.record(
            event.id, rule.id, rule.action, react_feed.QUEUED) else None
    # The unique event_id makes this row the claim: whoever inserts it acts, once. It is
    # written before anything leaves, so neither a second worker nor a crash can repeat it.
    if not await react_log.record(event.id, rule.id, rule.action, react_feed.CLAIMED):
        return None
    try:
        if rule.action == "draft":
            outcome = await draft(bot, owner_id, item, rule)
        else:
            outcome = await react_notify.notify(bot, owner_id, item, rule)
    except Exception:
        # Telegram may have accepted the message before failing: never retried on its own.
        log.exception("telegram react: event %s, delivery unknown", event.id)
        outcome = react_feed.UNKNOWN
    await react_feed.settle(event.id, outcome)
    return outcome


async def tick(bot: Bot, owner_id: int, draft: DraftHook | None = None) -> list[str]:
    """One pass: outcomes of the reactions it made. With the switch off it does nothing."""
    if not settings.enabled():
        return []
    if owner_id == 0:
        raise RuntimeError("OWNER_TELEGRAM_ID not set — refusing to send")
    last = await react_log.cursor()
    if last is None:
        await react_log.start_at_newest()
        return []
    rules = await react_rules.enabled_rules()
    outcomes = []
    for event in await react_feed.new_events(last, BATCH):
        outcome = await _react(bot, owner_id, event, rules, draft or draft_hook())
        if outcome is not None:
            outcomes.append(outcome)
        await react_log.advance(event.id)
    await react_notify.send_due_digests(bot, owner_id, rules)
    return outcomes


async def run_forever(bot: Bot, owner_id: int, interval_s: float = INTERVAL_S) -> None:
    while True:
        try:
            await tick(bot, owner_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("telegram react pass failed")
        await asyncio.sleep(interval_s)
