"""One message to the owner when the weekly BEER AI edition did not come out. Runs in the Studio loop.

Silence is right in two cases: the editor found no worthy news, and the channel is not switched on.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from html import escape

from vera_shared.beer_ai import CHANNEL, edition_end, edition_of, post_key
from vera_shared.db.engine import get_session
from vera_shared.owner_mail import box
from vera_shared.owner_mail.policy import Topic
from vera_shared.timeutil import utc_naive_now

from dashboard.console.department import editor_cover, editor_media
from dashboard.console.studio_team import state as st

PLAN = "beer-ai-weekly"
WATCH, LATE = timedelta(days=1), timedelta(hours=3)  # a run of the plan also lives three hours
PULT = "https://my.zapleo.com/#department"
ASK = "напишите DOT «Разберись с выпуском BEER AI»."
FAILED = "Субботний пост BEER AI не вышел"
NOT_WRITTEN = (FAILED, f"Редактор не закончил работу, поста нет. В группу ничего не ушло. Что сделать: {ASK}")
NO_COVER = (FAILED, f"Пост написан, но обложка не получилась. В группу ничего не ушло. Что сделать: {ASK}")
NOT_SENT = (FAILED, f"Пост и обложка готовы, но отправить их не удалось. В группу ничего не ушло. Что сделать: {ASK}")
UNCLEAR = ("Не знаю, вышел ли субботний пост BEER AI",
           "Telegram не подтвердил отправку, второй раз сервер не отправит. Что сделать: откройте группу "
           f"BEER AI Нячанг. Если поста там нет, {ASK}")
DELAYED = ("Субботний пост BEER AI задерживается",
           f"Пост написан, но ещё не отправлен. Сервер пробует до полуночи. Что сделать: если вечером поста нет, {ASK}")


def _post_trouble(post: st.Row, cover: st.Row | None, passed: timedelta) -> tuple[str, str] | None:
    if post["state"] == "unconfirmed":
        return UNCLEAR
    if post["state"] == "failed":
        # He pressed "Отмена" himself, and the bot reports a button that ran out of time.
        own = post.get("error") == "Telegram: cancelled" or post.get("delivery") == "pending"
        return None if own else NOT_SENT
    if post["state"] not in editor_media.OPEN:
        return None
    if cover and cover["state"] == "failed":
        return NO_COVER
    return DELAYED if passed > LATE and os.getenv("BEER_AI_CHANNEL_ID", "").strip() else None


async def _trouble(edition: str, passed: timedelta) -> tuple[str, str] | None:
    cover = await st.find(editor_cover.KIND, edition)
    if post := await st.find(editor_media.KIND, post_key(edition, CHANNEL)):
        return _post_trouble(post, cover, passed)
    run = await st.last_plan_run(PLAN)
    if run is None or edition_of(datetime.fromisoformat(run.get("scheduled_at") or run["at"])) != edition:
        return None
    # A cover is ordered only for an edition worth publishing: without it a finished run is a skip.
    return NOT_WRITTEN if run["state"] == "failed" or (run["state"] == "done" and cover) else None


async def check() -> None:
    now = datetime.fromisoformat(st.clock())
    passed = now - edition_end(now)
    if passed > WATCH:
        return
    edition = edition_of(now)
    key = f"beer-ai:{edition}"
    if await box.posted(key) or not (trouble := await _trouble(edition, passed)):
        return
    title, text = trouble
    async with get_session() as db:
        await box.post(db, key, Topic.ORDER_FAILED,
                       f'<b>{title}</b>\n{escape(text, quote=False)}\n<a href="{PULT}">Подробности в Пульте</a>',
                       utc_naive_now(), plain=f"{title}\n{text}\nПодробности в Пульте: {PULT}")
        await db.commit()
