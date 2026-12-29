"""The one place an approved pending row is sent: binding, card journal, last check, settle."""
from __future__ import annotations

from typing import Any

from telethon import TelegramClient
from vera_shared import telegram_duet as duet
from vera_shared.db import duet_pending as pending
from vera_shared.db import duet_usage as usage
from vera_shared.office import outbound_owner

from ingestor_telegram import duet_check, duet_standing
from ingestor_telegram import duet_dialogs as telegram


class _Voided(usage.Denied):
    def __init__(self, status_name: str) -> None:
        super().__init__(409, f"{status_name}_before_send")
        self.status_name = status_name


async def execute_approved(client: TelegramClient, pending_id: str) -> dict[str, Any]:
    """Send one row approved by the owner, by a recorded check or by his standing decision; every outcome clears its text."""
    item = await pending.take_approved(pending_id)
    if item is None:
        raise usage.Denied(409, "not_approved_or_revoked")
    try:
        unbound = item.client_id != duet.pinned_client() or not pending.intact(item)
    except pending.SecretMissing:
        unbound = True
    if unbound:
        await pending.settle(item.id, "rejected")
        await usage.record_owner_send(item.chat_id, item.id, "rejected", None)
        raise usage.Denied(409, "pending_tampered_or_unbound")
    try:
        card = await duet_check.begin(item)
    except Exception as exc:
        await pending.settle(item.id, "failed")
        await usage.record_owner_send(item.chat_id, item.id, "failed", None)
        if isinstance(exc, usage.Denied):
            raise
        raise usage.Denied(503, "card_journal_unavailable") from None

    async def last_check() -> None:
        # The coordinator check was spent before upload. Its owner order must still be open.
        if (card and item.attachment_id and item.notice_message_id is None
                and not await outbound_owner.words_of(card.room, card.task_id)):
            raise usage.Denied(409, "check_required")
        voided = "revoked" if duet_standing.withdrawn(item) else await pending.final_check(item.id)
        if voided is not None:
            raise _Voided(voided)

    try:
        await telegram.check_account(client)
        if item.attachment_id:
            message_id = await telegram.send_attachment(client, item, last_check)
        else:
            message_id = await telegram.send_approved(client, item.chat_id, item.text or "",
                                                      item.reply_to, last_check)
    except usage.Denied as exc:
        status = exc.status_name if isinstance(exc, _Voided) else "failed"
        await pending.settle(item.id, status)
        await usage.record_owner_send(item.chat_id, item.id, status, None)
        await duet_check.journal(card, item, status)
        raise exc from None
    except Exception:
        await pending.settle(item.id, "unknown")
        await usage.record_owner_send(item.chat_id, item.id, "unknown", None)
        await duet_check.journal(card, item, "unknown")
        raise usage.Denied(502, "telegram_unavailable_check_history") from None
    await pending.settle(item.id, "sent", message_id)
    await usage.record_owner_send(item.chat_id, item.id, "sent", message_id)
    await duet_check.journal(card, item, "sent", message_id)
    return {"pending_id": item.id, "status": "sent", "message_id": message_id}
