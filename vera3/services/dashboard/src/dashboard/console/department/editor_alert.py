"""A message to the owner when the weekly BEER AI edition did not come out. Runs in the Studio loop.

Silence is right in two cases: the editor found no worthy news, and the channel is not switched on.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from html import escape

from vera_shared.beer_ai import (
    CHANNEL,
    edition_end,
    edition_of,
    in_posting_window,
    post_key,
)
from vera_shared.db.engine import get_session
from vera_shared.owner_mail import box
from vera_shared.owner_mail.policy import Topic
from vera_shared.timeutil import utc_naive_now

from dashboard.console.department import editor_cover, editor_media
from dashboard.console.studio_team import state as st

PLAN = "beer-ai-weekly"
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


def _post_trouble(post: st.Row, cover: st.Row | None, now: datetime) -> tuple[str, str] | None:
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
    if not in_posting_window(now - GRACE):
        return NOT_SENT if state == "queued" else UNCLEAR  # the others may have reached Telegram
    return DELAYED if now - edition_end(now) > LATE else None


async def _trouble(edition: str, now: datetime) -> tuple[str, str] | None:
    cover = await st.find(editor_cover.KIND, edition)
    if post := await st.find(editor_media.KIND, post_key(edition, CHANNEL)):
        return _post_trouble(post, cover, now)
    # A run by hand is not the edition: it neither replaces the planned one nor speaks for it.
    run, slot = await st.last_scheduled_run(PLAN), edition_end(now)
    if run is None or datetime.fromisoformat(run["scheduled_at"]) != slot:
        return NOT_STARTED if now - slot > START else None
    # A cover is ordered only for an edition worth publishing: without it a finished run is a skip.
    return NOT_WRITTEN if run["state"] == "failed" or (run["state"] == "done" and cover) else None


async def check() -> None:
    now = datetime.fromisoformat(st.clock())
    if not os.getenv("BEER_AI_CHANNEL_ID", "").strip() or now - edition_end(now) > WATCH:
        return
    edition = edition_of(now)
    final = f"beer-ai:{edition}"
    if await box.posted(final) or not (trouble := await _trouble(edition, now)):
        return
    # A delay or an unknown result does not use up the message about the final failure.
    key = f"{final}:early" if trouble in EARLY else final
    if await box.posted(key):
        return
    title, text = trouble
    async with get_session() as db:
        await box.post(db, key, Topic.ORDER_FAILED,
                       f'<b>{title}</b>\n{escape(text, quote=False)}\n<a href="{PULT}">Подробности в Пульте</a>',
                       utc_naive_now(), plain=f"{title}\n{text}\nПодробности в Пульте: {PULT}")
        await db.commit()
