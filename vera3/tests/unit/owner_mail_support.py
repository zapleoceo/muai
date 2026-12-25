"""What the mail worker of the bot does with letters, for tests that watch a bot double."""
from __future__ import annotations

from bot_telegram.owner_mail_worker import deliver_due
from vera_shared.timeutil import utc_naive_now


async def deliver(bot, owner):
    async def send(html, _plain):
        return (await bot.send_message(owner, html)).message_id

    return await deliver_due(send, utc_naive_now())
