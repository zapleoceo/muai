"""Личные карточки никто не берёт: одна строка владельцу в Telegram с названием самой старой."""
from __future__ import annotations

from datetime import datetime, timedelta
from html import escape

from vera_shared.control import OFFICE_WAITING_SIGNAL, get_control
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.office import personal_wait
from vera_shared.office.intake_common import office_room
from vera_shared.owner_mail import box
from vera_shared.owner_mail.policy import Topic, digest_time
from vera_shared.room.attention import humanize
from vera_shared.room.stall_rules import short
from vera_shared.timeutil import utc_naive_now

KIND = "office_personal_watch"
#: Новые карточки за час собираются в одну строку.
REPEAT_AFTER = timedelta(hours=1)
TITLE_CHARS = 100
SETTINGS = "https://my.zapleo.com/#department"


def _line(cards: list[personal_wait.Untaken], obstacle: str, now: datetime) -> str:
    why = f"причина: {obstacle}" if obstacle else "свободный исполнитель есть, но карточку ещё не взял"
    return f"Личных карточек без исполнителя: {len(cards)}, дольше всех {humanize(now - cards[0].since)}: «{short(cards[0].title, TITLE_CHARS)}»; {why}."


async def check_personal() -> None:
    """О каждой карточке сообщается один раз, пока её не возьмут и не вернут."""
    room, now = office_room(), utc_naive_now()
    if await get_control(OFFICE_WAITING_SIGNAL, "1") == "0":
        return
    if not digest_time(now):  # ночью ждут до утра, сама тревога уходит владельцу сразу
        return
    async with get_session() as s:
        row = await s.get(Item, (KIND, room), with_for_update=True)
        state = row.body if row else {"told": {}, "at": None}
        if state["at"] and now - datetime.fromisoformat(state["at"]) < REPEAT_AFTER:
            return
        cards = await personal_wait.untaken(s, room, now)
        if all(state["told"].get(card.task_id) == card.fence for card in cards):
            return
        text = _line(cards, await personal_wait.obstacle(s, room, cards[0], now), now)
        await box.post(s, f"personal-wait:{room}:{now.isoformat()}", Topic.PERSONAL_WAIT,
                       f'{escape(text, quote=False)} <a href="{SETTINGS}">Кто ведёт личное</a>', now,
                       plain=f"{text} Кто ведёт личное: {SETTINGS}")
        body = {"told": {card.task_id: card.fence for card in cards}, "at": now.isoformat()}
        if row is None:
            s.add(Item(kind=KIND, id=room, body=body))
        else:
            row.body = body
        await s.commit()
