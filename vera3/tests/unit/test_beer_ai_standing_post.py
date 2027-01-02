"""The editor's own Hub agent and the owner's standing permit for one weekly post. Everything is synthetic."""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bot_telegram import duet_approval, own_messages
from dashboard.console.department import editor_hub, editor_media
from dashboard.console.studio_team import state as st
from editor_kit import CAPTION, install, post, ready_cover, stored
from ingestor_telegram import duet_approved, duet_standing
from sqlalchemy import delete, update
from telegram_duet_support import SECRET as INTERNAL
from test_editor_media import Hub
from test_telegram_duet_approval import OWNER
from test_telegram_hub import add_agent, apps, call, payload
from test_telegram_hub_check import OTHER, refused
from test_telegram_upload import PHOTO, Files, chunk, parts
from vera_shared import telegram_duet as duet
from vera_shared.beer_ai import (
    ICT,
    edition_of,
    photo_name,
    post_key,
    post_request_id,
)
from vera_shared.beer_ai import OWNER as TO_OWNER
from vera_shared.db import duet_media
from vera_shared.db import duet_pending as pending
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_hub import HubUpstreamRow
from vera_shared.telegram_text import hidden_links

pytestmark = pytest.mark.asyncio
CHANNEL, TEXT = -22, CAPTION
VISIBLE = hidden_links(TEXT)[0]
WEEKLY = "2026-12-26"
FLAG = "BEER_AI_STANDING_POST"
NOW = datetime(2026, 12, 26, 4, 5, tzinfo=UTC)
THIS, PAST = (post_request_id(edition, CHANNEL) for edition in ("2026-12-26", "2026-12-19"))


async def save(target="@aibeernhatrang", edition=WEEKLY, **values):
    """The post as the editor stores it before its prepare call."""
    await st.put("editor_post", post_key(edition, target), {
        "edition": edition, "target": target, "caption": TEXT, "state": "preparing",
        "sha256": chunk(PHOTO)["sha256"], **values})


async def forget():
    async with get_session() as db:
        await db.execute(delete(ConsoleStudioItemRow).where(ConsoleStudioItemRow.kind == "editor_post"))


@asynccontextmanager
async def editor(monkeypatch, *, permit: str = "on"):
    monkeypatch.setenv("BEER_AI_CHANNEL_ID", str(CHANNEL))
    monkeypatch.setenv(FLAG, permit)
    monkeypatch.setattr(duet_standing, "_now", lambda: NOW)
    async with apps(monkeypatch) as a:
        for name in ("dot", OTHER):
            await add_agent(name, allow=("personal/telegram",))
        a.telegram.upload_file = AsyncMock(return_value="file")
        a.telegram.send_file = AsyncMock(return_value=SimpleNamespace(id=42))
        await save()
        yield a


async def staged(a, agent=duet.EDITOR, **kw):
    args = {"data": PHOTO, "mode": "photo", "filename": photo_name(WEEKLY), **kw}
    return payload(await call(a, "telegram_upload_part", agent=agent, **chunk(**args)))["attachment_id"]


async def prepare(a, ident, agent=duet.EDITOR, **kw):
    return await call(a, "telegram_send_prepare", agent=agent, **{
        "chat_id": CHANNEL, "text": TEXT, "request_id": THIS, "attachment_id": ident, **kw})


async def set_connector(**values):
    async with get_session() as db:
        await db.execute(update(HubUpstreamRow).values(**values))


async def test_current_edition_goes_out_once_without_a_button(sqlite_db, monkeypatch) -> None:
    async with editor(monkeypatch) as a:
        ident = await staged(a)
        sent = payload(await prepare(a, ident))
        assert (sent["status"], sent["message_id"]) == ("sent", 42) and not await parts()
        args, options = a.telegram.send_file.await_args
        assert args[0] == CHANNEL and options["caption"] == VISIBLE
        assert not await pending.unannounced()
        assert payload(await prepare(a, ident))["message_id"] == 42
        status = payload(await call(a, "telegram_send_status", agent=duet.EDITOR, pending_id=sent["pending_id"]))
        assert status["status"] == "sent"
        a.telegram.send_file.assert_awaited_once()


async def test_second_post_of_the_edition_is_refused_even_after_a_new_grant(sqlite_db, monkeypatch) -> None:
    async with editor(monkeypatch) as a:
        await prepare(a, await staged(a))
        await set_connector(access_generation=7)
        ident = await staged(a)
        await save(caption=TEXT + "b")
        assert "request_id_reused" in refused(await prepare(a, ident, text=TEXT + "b"))
        await save()
        assert payload(await prepare(a, ident))["message_id"] == 42
        a.telegram.send_file.assert_awaited_once()


@pytest.mark.parametrize("chat,request_id", [(CHANNEL, PAST), (CHANNEL, "beer-ai:extra-post"), (OWNER, "beer-ai:extra-post"),
                                             (OWNER, THIS)])
async def test_any_other_request_id_is_refused(sqlite_db, monkeypatch, chat, request_id) -> None:
    async with editor(monkeypatch) as a:
        await save(TO_OWNER)
        ident = await staged(a, chat_id=chat)
        assert "edition_mismatch" in refused(await prepare(a, ident, chat_id=chat, request_id=request_id))
        a.telegram.send_file.assert_not_awaited()


async def test_owner_gets_one_test_post_on_any_day(sqlite_db, monkeypatch) -> None:
    async with editor(monkeypatch, permit="off") as a:
        monkeypatch.setattr(duet_standing, "_now", lambda: datetime(2026, 12, 30, 12, tzinfo=ICT))
        await save(TO_OWNER)
        ident = await staged(a, chat_id=OWNER)
        mine = {"chat_id": OWNER, "request_id": post_request_id(WEEKLY, OWNER)}
        first = payload(await prepare(a, ident, **mine))
        assert first["status"] == "queued"
        assert "edition_mismatch" in refused(await prepare(a, ident, chat_id=OWNER, request_id="beer-ai:second-post"))
        assert payload(await prepare(a, ident, **mine)) == first
        bot = Files()
        for _ in range(2):
            await own_messages.deliver_queued(bot, OWNER)
        assert len(bot.files) == 1


@pytest.mark.parametrize("saved,sent", [
    ({"caption": TEXT + "b"}, {}), ({"sha256": "1" * 64}, {}), ({"sha256": None}, {}), ({"state": "queued"}, {}),
    ({"state": "failed"}, {}), ({"caption": f"{TEXT} www.x.io"}, {"text": f"{TEXT} www.x.io"}), ({}, {"text": TEXT + "b"})])
async def test_only_the_saved_post_passes(sqlite_db, monkeypatch, saved, sent) -> None:
    async with editor(monkeypatch) as a:
        await save(**saved)
        assert "edition_mismatch" in refused(await prepare(a, await staged(a), **sent))
        assert not await pending.unannounced()
        a.telegram.send_file.assert_not_awaited()


async def test_changed_photo_is_refused(sqlite_db, monkeypatch) -> None:
    async with editor(monkeypatch) as a:
        assert "edition_mismatch" in refused(await prepare(a, await staged(a, data=PHOTO + b"x")))
        a.telegram.send_file.assert_not_awaited()


async def test_without_a_saved_post_nothing_is_prepared(sqlite_db, monkeypatch) -> None:
    async with editor(monkeypatch) as a:
        await forget()
        assert "edition_mismatch" in refused(await prepare(a, await staged(a)))


async def test_without_the_permit_the_owner_gets_his_button(sqlite_db, monkeypatch) -> None:
    async with editor(monkeypatch, permit="off") as a:
        ready = payload(await prepare(a, await staged(a)))
        assert ready["status"] == "pending"
        bot = Files()
        await duet_approval._show_previews(bot, OWNER)
        assert "Редактор BEER AI просит" in duet_approval.preview_html(await pending.get(ready["pending_id"]))
        a.telegram.send_file.assert_not_awaited()
        assert await pending.decide(ready["pending_id"], bot.next_id, True) == "approved"
        await duet_approved.execute_approved(a.telegram, ready["pending_id"])
        a.telegram.send_file.assert_awaited_once()


@pytest.mark.parametrize("day,hour,minute,status", [
    (30, 12, 0, "pending"), (26, 10, 59, "pending"), (26, 11, 0, "sent"), (26, 23, 59, "sent"), (27, 0, 0, "pending")])
async def test_permit_holds_only_on_saturday_from_eleven(sqlite_db, monkeypatch, day, hour, minute, status) -> None:
    async with editor(monkeypatch) as a:
        moment = datetime(2026, 12, day, hour, minute, tzinfo=ICT)
        monkeypatch.setattr(duet_standing, "_now", lambda: moment)
        edition = edition_of(moment)
        await save(edition=edition)
        ident = await staged(a, filename=photo_name(edition))
        request_id = post_request_id(edition, CHANNEL)
        assert payload(await prepare(a, ident, request_id=request_id))["status"] == status
        assert a.telegram.send_file.await_count == (status == "sent")


async def test_old_edition_gets_no_permit_when_eleven_passes_during_the_preview(sqlite_db, monkeypatch) -> None:
    async with editor(monkeypatch) as a:
        old = "2026-12-19"
        await save(edition=old)
        monkeypatch.setattr(duet_standing, "_now", lambda: datetime(2026, 12, 26, 10, 59, 50, tzinfo=ICT))
        ident = await staged(a, filename=photo_name(old))
        dialogs = a.telegram.iter_dialogs

        async def slow():
            monkeypatch.setattr(duet_standing, "_now", lambda: datetime(2026, 12, 26, 11, 0, 5, tzinfo=ICT))
            async for dialog in dialogs():
                yield dialog
        a.telegram.iter_dialogs = slow
        assert payload(await prepare(a, ident, request_id=PAST))["status"] == "pending"
        assert duet_standing._now().hour == 11
        a.telegram.send_file.assert_not_awaited()


async def test_editor_reaches_only_two_chats_and_only_with_a_photo_post(sqlite_db, monkeypatch) -> None:
    async with editor(monkeypatch) as a:
        ident = await staged(a)
        wrong = [{"chat_id": 11}, {"attachment_id": None}, {"text": ""}, {"text": " "}, {"reply_to": 5}, {"task_id": "card"},
                 {"attachment_id": None, "chat_id": OWNER}]
        for kw in wrong:
            assert "insufficient_scope" in refused(await prepare(a, ident, **kw)), kw
        for kw in ({"chat_id": 11}, {"mode": "document"}):
            args = {"data": PHOTO, "mode": "photo", "filename": "cover.png", **kw}
            assert "insufficient_scope" in refused(await call(
                a, "telegram_upload_part", agent=duet.EDITOR, **chunk(**args))), kw
        monkeypatch.delenv("BEER_AI_CHANNEL_ID")
        assert "insufficient_scope" in refused(await prepare(a, ident))
        a.telegram.send_file.assert_not_awaited()


@pytest.mark.parametrize("tool,args", [
    ("chats", {}), ("history", {"chat_id": CHANNEL}), ("search", {"query": "synthetic"}),
    ("file", {"chat_id": CHANNEL, "message_id": 1}), ("check", {"pending_id": "0" * 32})])
async def test_editor_reads_nothing(sqlite_db, monkeypatch, tool, args) -> None:
    async with editor(monkeypatch) as a:
        name = "telegram_send_check" if tool == "check" else f"telegram_{tool}"
        denied = (await call(a, name, agent=duet.EDITOR, **args)).json()["result"]
        assert denied["isError"] is True
        direct = await a.private.post(f"/hub/{tool}", json=args, headers={
            "X-Internal-Secret": INTERNAL, "X-Vera-Hub-Agent": duet.EDITOR})
        assert direct.status_code == 403 and not a.telegram.account_checks


async def test_editor_sees_only_its_own_send(sqlite_db, monkeypatch) -> None:
    async with editor(monkeypatch) as a:
        foreign = payload(await prepare(a, await staged(a, agent="dot"), agent="dot"))
        assert "pending_not_found" in refused(await call(
            a, "telegram_send_status", agent=duet.EDITOR, pending_id=foreign["pending_id"]))


@pytest.mark.parametrize("agent", ["dot", OTHER])
async def test_other_agents_get_no_permit(sqlite_db, monkeypatch, agent) -> None:
    async with editor(monkeypatch) as a:
        ident = await staged(a, agent=agent)
        ready = payload(await prepare(a, ident, agent=agent))
        assert ready["status"] == "pending"
        a.telegram.send_file.assert_not_awaited()


async def test_editor_needs_the_connector_switched_on(sqlite_db, monkeypatch) -> None:
    async with editor(monkeypatch) as a:
        await set_connector(enabled=False)
        assert (await prepare(a, "0" * 64)).status_code == 403


async def _left_approved(a, monkeypatch) -> str:
    """The service stopped between the approval and the send."""
    execute = duet_approved.execute_approved
    monkeypatch.setattr(duet_approved, "execute_approved", AsyncMock(side_effect=duet_standing.Denied(503, "stopped")))
    ready = payload(await prepare(a, await staged(a)))
    monkeypatch.setattr(duet_approved, "execute_approved", execute)
    assert ready["status"] == "approved"
    return ready["pending_id"]


async def test_repeat_finishes_a_post_left_by_a_restart(sqlite_db, monkeypatch) -> None:
    async with editor(monkeypatch) as a:
        await _left_approved(a, monkeypatch)
        ident = duet_media.attachment_id(photo_name(WEEKLY), "photo", chunk(PHOTO)["sha256"])
        for _ in range(2):
            assert payload(await prepare(a, ident))["status"] == "sent"
        a.telegram.send_file.assert_awaited_once()


@pytest.mark.parametrize("stop", ["agent", "flag", "channel", "window", "next edition"])
async def test_approved_post_is_revoked_before_sending(sqlite_db, monkeypatch, stop) -> None:
    async with editor(monkeypatch) as a:
        key = await _left_approved(a, monkeypatch)
        if stop == "agent":
            await set_connector(enabled=False)
        elif stop == "window":
            monkeypatch.setattr(duet_standing, "_now", lambda: datetime(2026, 12, 27, tzinfo=ICT))
        elif stop == "next edition":
            monkeypatch.setattr(duet_standing, "_now", lambda: datetime(2027, 1, 2, 11, 5, tzinfo=ICT))
        else:
            monkeypatch.setenv(*((FLAG, "off") if stop == "flag" else ("BEER_AI_CHANNEL_ID", "-33")))
        with pytest.raises(duet_standing.Denied):
            await duet_approved.execute_approved(a.telegram, key)
        assert (await pending.get(key)).status == "revoked" and not await parts()
        a.telegram.send_file.assert_not_awaited()


async def test_flag_turned_off_during_the_upload_stops_the_post(sqlite_db, monkeypatch) -> None:
    async with editor(monkeypatch) as a:
        async def upload(*_args, **_kw):
            monkeypatch.setenv(FLAG, "off")
            return "file"
        a.telegram.upload_file = AsyncMock(side_effect=upload)
        assert payload(await prepare(a, await staged(a)))["status"] == "revoked"
        a.telegram.send_file.assert_not_awaited()


async def test_unknown_outcome_is_told_and_never_repeated(sqlite_db, monkeypatch) -> None:
    async with editor(monkeypatch) as a:
        a.telegram.send_file = AsyncMock(side_effect=RuntimeError("lost"))
        ident = await staged(a)
        for _ in range(2):
            assert payload(await prepare(a, ident))["status"] == "unknown"
        a.telegram.send_file.assert_awaited_once()


@pytest.mark.parametrize("lost", [None, "telegram_send_prepare"])
async def test_whole_way_from_the_editor_to_the_receipt(sqlite_db, monkeypatch, lost) -> None:
    install(monkeypatch)
    async with editor(monkeypatch) as a:
        await forget()
        hub = Hub(a, monkeypatch)
        hub.lose = lost
        monkeypatch.setattr(editor_hub, "call", hub.call)
        await ready_cover()
        await post()
        await post("@aibeernhatrang")
        bot = Files()
        for _ in range(5):
            await editor_media.advance()
            await own_messages.deliver_queued(bot, OWNER)
        assert (await stored("@aibeernhatrang"))["receipt"]["message_id"] == 42
        assert len(bot.files) == 1 and (await stored())["state"] == "sent"
        a.telegram.send_file.assert_awaited_once()


async def test_daily_late_send_and_next_slot_cannot_publish_twice_on_same_civil_day(sqlite_db, monkeypatch):
    async with editor(monkeypatch) as a:
        monkeypatch.setenv("BEER_AI_DAILY_EDITION", "on")
        for stamp, edition, expected in [
            (datetime(2026, 12, 28, 0, 30, tzinfo=ICT), "2026-12-27", "sent"),
            (datetime(2026, 12, 28, 11, 5, tzinfo=ICT), "2026-12-28", "revoked"),
            (datetime(2026, 12, 29, 11, 5, tzinfo=ICT), "2026-12-29", "sent"),
        ]:
            monkeypatch.setattr(duet_standing, "_now", lambda stamp=stamp: stamp)
            await save(edition=edition, cadence="daily")
            ident = await staged(a, filename=photo_name(edition))
            opts = {"request_id": post_request_id(edition, CHANNEL)}
            sent = payload(await prepare(a, ident, **opts))
            assert sent["status"] == expected
            again = payload(await prepare(a, ident, **opts))
            assert again["pending_id"] == sent["pending_id"] and again["status"] == expected
        assert a.telegram.send_file.await_count == 2
        assert (await st.require("editor_day_send", "2026-12-28"))["edition"] == "2026-12-27"
        assert (await st.require("editor_day_send", "2026-12-29"))["edition"] == "2026-12-29"


async def test_daily_unknown_send_is_not_repeated_or_replaced_same_day(sqlite_db, monkeypatch):
    async with editor(monkeypatch) as a:
        monkeypatch.setenv("BEER_AI_DAILY_EDITION", "on")
        monkeypatch.setattr(duet_standing, "_now", lambda: datetime(2026, 12, 28, 0, 30, tzinfo=ICT))
        await save(edition="2026-12-27", cadence="daily")
        ident = await staged(a, filename=photo_name("2026-12-27"))
        a.telegram.send_file.side_effect = TimeoutError("synthetic unknown")
        opts = {"request_id": post_request_id("2026-12-27", CHANNEL)}
        assert payload(await prepare(a, ident, **opts))["status"] == "unknown"
        assert payload(await prepare(a, ident, **opts))["status"] == "unknown"
        monkeypatch.setattr(duet_standing, "_now", lambda: datetime(2026, 12, 28, 11, 5, tzinfo=ICT))
        await save(edition="2026-12-28", cadence="daily")
        assert payload(await prepare(a, await staged(a, filename=photo_name("2026-12-28")),
                                     request_id=post_request_id("2026-12-28", CHANNEL)))["status"] == "revoked"
        a.telegram.send_file.assert_awaited_once()


async def test_daily_cutover_revokes_legacy_pending_even_on_same_saturday(sqlite_db, monkeypatch):
    from vera_shared.db.duet_usage import Denied

    async with editor(monkeypatch, permit="off") as a:
        ready = payload(await prepare(a, await staged(a)))
        bot = Files()
        await duet_approval._show_previews(bot, OWNER)
        assert await pending.decide(ready["pending_id"], bot.next_id, True) == "approved"
        monkeypatch.setenv("BEER_AI_DAILY_EDITION", "on")
        with pytest.raises(Denied, match="revoked_before_send"):
            await duet_approved.execute_approved(a.telegram, ready["pending_id"])
        assert (await pending.get(ready["pending_id"])).status == "revoked"
        a.telegram.send_file.assert_not_awaited()
