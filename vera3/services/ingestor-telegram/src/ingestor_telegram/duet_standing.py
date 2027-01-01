"""The BEER AI editor: one photo per edition, to the owner or to one channel.

The owner's standing decision of 2026-12-29 replaces his button for the current edition in the channel while
BEER_AI_STANDING_POST is on, in the current edition window (legacy Saturday or daily 24h). The row still goes through telegram_duet_pending: `prepare_key` gives an edition
one row whatever the access generation, so its primary key makes a second post impossible.
"""
from __future__ import annotations

import logging
import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel
from vera_shared import beer_ai, flags
from vera_shared import telegram_duet as duet
from vera_shared.db import beer_ai_delivery, duet_media
from vera_shared.db import duet_pending as pending
from vera_shared.db.duet_usage import Denied
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.hub.telegram import family_agent

from ingestor_telegram import duet_own
from ingestor_telegram.duet_requests import Prepare

log = logging.getLogger(__name__)
NEXT = "Approved by the owner's standing decision, the server sends it once; poll telegram_send_status."


def _now() -> datetime:
    return datetime.now(UTC)


def _is_channel(chat_id: int) -> bool:
    return chat_id < 0 and os.getenv("BEER_AI_CHANNEL_ID", "").strip() == str(chat_id)


async def check_arguments(args: BaseModel) -> None:
    """What the editor may ask for: a photo with a caption, for the owner or the channel."""
    if isinstance(args, duet_media.Upload):
        fits = args.mode == "photo"
    elif isinstance(args, Prepare):
        fits = bool(args.attachment_id and args.text.strip()) and args.reply_to is None and args.task_id is None
    else:
        return
    if not fits or not (duet_own.is_owner(args.chat_id) or _is_channel(args.chat_id)):
        raise Denied(403, "insufficient_scope")
    if isinstance(args, Prepare) and not await _is_saved_post(args):
        raise Denied(409, "edition_mismatch")


async def _is_saved_post(args: Prepare) -> bool:
    """The send is exactly the post the editor saved for the current edition and this chat, under its one id."""
    period = beer_ai.cadence()
    edition = beer_ai.edition_of(_now(), period)
    if args.request_id != beer_ai.post_request_id(edition, args.chat_id) or beer_ai.caption_problem(args.text):
        return False
    target = beer_ai.CHANNEL if _is_channel(args.chat_id) else beer_ai.OWNER
    async with get_session() as db:
        row = await db.get(ConsoleStudioItemRow, (beer_ai.POST_KIND, beer_ai.post_key(edition, target)))
    saved = row.body if row else {}
    # The id is a keyed digest of the name, the mode and the SHA-256, `put` and `inspect` hold the bytes to it.
    return (saved.get("cadence", "weekly") == period and saved.get("state") in ("preparing", "prepared") and saved.get("caption") == args.text
            and bool(saved.get("sha256")) and args.attachment_id == duet_media.attachment_id(
                beer_ai.photo_name(edition), "photo", saved["sha256"]))


def _open(chat_id: int, family: str, key: str) -> bool:
    """The standing decision holds now for this row: switched on, this channel, Saturday from 11:00 to midnight ICT,
    and the row id is the one of the edition current at this very moment."""
    now, period = _now(), beer_ai.cadence()
    return (flags.on("BEER_AI_STANDING_POST") and _is_channel(chat_id) and beer_ai.in_posting_window(now, period)
            and key == pending.prepare_key(family, beer_ai.post_request_id(beer_ai.edition_of(now, period), chat_id)))


def permits(args: Prepare, family: str) -> bool:
    """True when this send needs no button. The edition is compared again: 11:00 may pass after `check_arguments`."""
    return (family_agent(family) == duet.EDITOR and args.request_id is not None
            and _open(args.chat_id, family, pending.prepare_key(family, args.request_id)))


def is_standing(item: pending.Pending) -> bool:
    """Approved without a preview: the owner's button always leaves the id of its message."""
    return (family_agent(item.grant_family) == duet.EDITOR and item.notice_message_id is None
            and item.status in ("approved", "sending"))


def withdrawn(item: pending.Pending) -> bool:
    return is_standing(item) and not _open(item.chat_id, item.grant_family, item.id)


async def reserve_daily_send(item: pending.Pending) -> bool:
    """The actual channel send gate, including button-approved sends and restarted processes.

    A second edition cannot use the same ICT civil day even if the preceding edition
    arrived late or Telegram never returned a receipt.
    """
    if family_agent(item.grant_family) != duet.EDITOR or beer_ai.cadence() != "daily":
        return True
    if not _is_channel(item.chat_id):
        return duet_own.is_owner(item.chat_id)
    now = _now()
    edition = beer_ai.edition_of(now, "daily")
    request_id = beer_ai.post_request_id(edition, item.chat_id)
    if item.id != pending.prepare_key(item.grant_family, request_id) or not item.attachment_id or not item.text:
        return False
    # A legacy Saturday pending send can have the identical date key at cutover.
    # Re-read the canonical saved post, not just the pending ID, before reserving.
    if not await _is_saved_post(Prepare(chat_id=item.chat_id, request_id=request_id, text=item.text,
                                       attachment_id=item.attachment_id)):
        return False
    return await beer_ai_delivery.reserve(edition, item.id, now)


async def confirm_daily_send(item: pending.Pending) -> None:
    if beer_ai.cadence() == "daily" and family_agent(item.grant_family) == duet.EDITOR and _is_channel(item.chat_id):
        try:
            await beer_ai_delivery.confirm(item.id, _now())
        except Exception as exc:
            # Send is already settled; an unconfirmed marker conservatively blocks the next day.
            log.warning("BEER AI day receipt unavailable: %s", type(exc).__name__)


async def deliver(result: dict[str, Any], execute: Callable[[str], Awaitable[Any]]) -> dict[str, Any]:
    """Send a post under the permit. A repeated request finishes what a restart left approved.

    A failure is told by the status, not by an error: the row is already closed and will not be sent again.
    """
    item = await pending.get(result["pending_id"])
    if item is None or item.status != "approved" or not is_standing(item):
        return result
    try:
        await execute(item.id)
    except Denied as exc:
        log.info("BEER AI post %s: %s", item.id, exc.reason)
    done = await pending.get(item.id) or item
    return {**result, "status": done.status, "message_id": done.message_id}
