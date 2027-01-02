"""A message to the owner when the weekly BEER AI edition did not come out. Runs in the Studio loop.

Silence is right in two cases: the editor found no worthy news, and the channel is not switched on.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from html import escape

from vera_shared.beer_ai import (
    CHANNEL,
    DAY,
    PLAN,
    Cadence,
    cadence,
    edition_end,
    in_posting_window,
    post_key,
)
from vera_shared.db.engine import get_session
from vera_shared.owner_mail import box
from vera_shared.owner_mail.policy import Topic
from vera_shared.timeutil import utc_naive_now

from dashboard.console.department import editor_cover, editor_media
from dashboard.console.studio_team import state as st

WATCH, LATE = timedelta(days=1), timedelta(hours=3)  # a run of the plan also lives three hours
START = timedelta(minutes=30)  # the planned run appears within seconds
GRACE = timedelta(minutes=10)  # a send begun before midnight gets its answer
PULT = "https://my.zapleo.com/#department"
ASK = "напишите DOT «Разберись с выпуском BEER AI»."
FAILED = "Субботний пост BEER AI не вышел"
NOT_WRITTEN = (FAILED, f"Редактор не закончил работу, поста нет. В группу ничего не ушло. Что сделать: {ASK}")
NOT_STARTED = (FAILED, f"Сервер не начал выпуск по расписанию, поста нет. В группу ничего не ушло. Что сделать: {ASK}")
NO_COVER = (FAILED, f"Пост написан, но обложка не получилась. В группу ничего не ушло. Что сделать: {ASK}")
NOT_SENT = (FAILED, f"Пост написан, но отправить его не удалось. В группу ничего не ушло. Что сделать: {ASK}")
UNCLEAR = ("Не знаю, вышел ли субботний пост BEER AI",
           "Telegram не подтвердил отправку, второй раз сервер не отправит. Что сделать: откройте группу "
           f"BEER AI Нячанг. Если поста там нет, {ASK}")
DELAYED = ("Субботний пост BEER AI задерживается",
           f"Пост написан, но ещё не отправлен. Сервер пробует до полуночи. Что сделать: если вечером поста нет, {ASK}")
EARLY = (UNCLEAR, DELAYED)  # one of them per edition


def _post_trouble(post: st.Row, cover: st.Row | None, now: datetime, slot: datetime, period: Cadence) -> tuple[str, str] | None:
    state, asked = post["state"], post.get("delivery") == "pending"  # asked: he has the buttons, not the permit
    if state == "unconfirmed":
        return UNCLEAR
    if state == "failed":
        # He pressed "Отмена" himself, and the bot reports a button that ran out of time.
        own = post.get("error") == "Telegram: cancelled" or (post.get("error") == "Telegram: expired" and asked)
        return None if own else NOT_SENT
    if state not in editor_media.OPEN:
        return None
    if cover and cover["state"] == "failed":
        return NO_COVER
    if asked:
        return None
    if (now - slot >= DAY + GRACE if period == "daily" else not in_posting_window(now - GRACE)):
        return NOT_SENT if state == "queued" else UNCLEAR  # the others may have reached Telegram
    return DELAYED if now - slot > LATE else None


async def _trouble(slot: datetime, now: datetime, period: Cadence, *, previous: bool = False) -> tuple[str, str] | None:
    edition = slot.date().isoformat()
    cover = await st.find(editor_cover.KIND, edition)
    post = await st.find(editor_media.KIND, post_key(edition, CHANNEL))
    if post and post.get("cadence", "weekly") == period:
        return _post_trouble(post, cover, now, slot, period)
    run = await st.scheduled_run(PLAN, slot)
    if period == "daily":
        if post or (cover and cover.get("cadence", "weekly") != period) or (run and run.get("cadence") != "daily"):
            return None  # the former schedule is not replayed or reported as a new daily failure
        if previous and run is None:
            return None  # no invented missed edition before the cutover
    if run is None:
        return NOT_STARTED if now - slot > START else None
    # A cover is ordered only for an edition worth publishing: without it a finished run is a skip.
    return NOT_WRITTEN if run["state"] == "failed" or (run["state"] == "done" and cover) else None


async def _notify(slot: datetime, now: datetime, period: Cadence, *, previous: bool = False) -> None:
    edition = slot.date().isoformat()
    final = f"beer-ai:{edition}"
    if await box.posted(final) or not (trouble := await _trouble(slot, now, period, previous=previous)):
        return
    key = f"{final}:early" if trouble in EARLY else final
    if await box.posted(key):
        return
    title, text = trouble
    if period == "daily":
        title = title.replace("Субботний", "Дневной").replace("субботний", "дневной")
        text = text.replace("до полуночи", "до 11:00 ICT следующего дня").replace("вечером", "к концу окна")
    async with get_session() as db:
        await box.post(db, key, Topic.ORDER_FAILED,
                       f'<b>{title}</b>\n{escape(text, quote=False)}\n<a href="{PULT}">Подробности в Пульте</a>',
                       utc_naive_now(), plain=f"{title}\n{text}\nПодробности в Пульте: {PULT}")
        await db.commit()


async def check() -> None:
    now, period = datetime.fromisoformat(st.clock()), cadence()
    slot = edition_end(now, period)
    if not os.getenv("BEER_AI_CHANNEL_ID", "").strip() or now - slot > WATCH:
        return
    if period == "daily" and now - slot <= DAY:
        # The previous daily run may have reached its final state just after 11:00.
        # Never fabricate a missing run for dates before mode activation.
        await _notify(slot - DAY, now, period, previous=True)
    await _notify(slot, now, period)
