"""Task sources are explicit, private and loaded outside the live task store."""
# ruff: noqa: F811
import pytest
from console_kit import client, console_app
from test_console_browser import chromium, open_console, served, shot  # noqa: F401
from test_inbox_dispatch import add, event
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow

pytestmark = pytest.mark.asyncio


def task(key, refs=None):
    return RoomTaskRow(room="main", task_id=key, title="Согласовать план встречи",
                       created_by="dot", refs=refs or [], project="personal")


async def test_private_source_references_and_public_request(sqlite_db):
    refs = [{"kind": "event", "ref": "42"}, {"kind": "event", "ref": "43"},
            {"kind": "url", "ref": "https://example.org/plan"},
            {"kind": "url", "ref": "https://example.org/?token=secret"},
            {"kind": "url", "ref": "javascript:alert(1)"}, {"kind": "source", "ref": "private"}]

    def message(mid, key, body, to=None):
        return RoomMessageRow(room="main", task_id=key, from_agent="dot", status="request",
                              message_id=mid, to_agent=to, body=body)

    await add(sqlite_db, task("vera-inbox-42", refs), task("manual"),
              message("1", "manual", "private", "some_agent"),
              message("2", "manual", "Запрос token=private-detail"),
              message("3", "vera-inbox-42", "private mirror"))
    path = "/console/api/tasks/main/vera-inbox-42/source"
    async with client(console_app(), signed_in=False) as c:
        assert (await c.get(path)).status_code == 401
    async with client(console_app()) as c:
        assert (await c.get(path, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
        result = await c.get(path)
        assert result.headers["cache-control"] == "no-store"
        assert result.json() == {
            "events": ["42", "43"],
            "links": ["https://example.org/plan"],
            "ci_attempts": [],
            "message": None,
        }
        manual = await c.get("/console/api/tasks/main/manual/source")
        assert "Запрос" in manual.text and "private" not in manual.text
        assert (await c.get("/console/api/tasks/main/missing/source")).status_code == 404


@pytest.mark.parametrize("width", [375, 1280])
async def test_source_in_place(served, chromium, sqlite_db, width):
    item = event(42, source="manual", meta={})
    item.content_text = ("From: Анна Кузнецова <anna@example.org>\nSubject: Встреча в четверг\n---\n"
                         "Добрый день!\n\nПодтвердите, пожалуйста, время встречи и посмотрите план обсуждения."
                         "\n\nhttps://example.org/agenda")
    await add(sqlite_db, task("vera-inbox-42"), item)
    page, problems = await open_console(chromium, served, width, "#task:main:vera-inbox-42")
    try:
        requests = []
        page.on("request", lambda req: requests.append(req.url))
        await page.locator("[data-key=details] > summary").click()
        source = page.locator(".task-source").first
        summary = source.locator(":scope > summary")
        await summary.wait_for()
        url = page.url
        assert not await source.locator(".source-prose").count()
        assert (await summary.bounding_box())["height"] >= 44
        await summary.focus()
        await page.keyboard.press("Enter")
        await source.get_by_text("Анна Кузнецова", exact=True).wait_for()
        assert await source.locator(".source-prose p").count() == 3
        assert await source.locator("a").get_attribute("href") == "https://example.org/agenda"
        assert not any(r.startswith("https://example.org") for r in requests)
        assert page.url == url and len(page.context.pages) == 1
        assert await source.evaluate("e => e.scrollWidth <= e.clientWidth")
        await shot(page, f"task-source-{width}")
        await summary.click()
        await source.locator(".source-prose").wait_for(state="detached")
        assert not problems
    finally:
        await page.context.close()


async def test_reverse_links_cover_voice_mail_and_receipts(sqlite_db):
    from vera_shared.db.models_inbox import InboxItemRow
    from vera_shared.db.models_office_mail import OfficeMailItemRow
    from vera_shared.db.models_voice import VoiceCommandRow
    from vera_shared.timeutil import utc_naive_now

    await add(sqlite_db, task("read"), VoiceCommandRow(command_id="v", spoken_at=utc_naive_now(),
                                                        task_id="read", event_id=8),
              OfficeMailItemRow(key="a", kind="ci", decision="ok", task_ids=["x", "read"], event_id=9),
              OfficeMailItemRow(key="b", kind="ci", decision="ok", task_ids=["read-other"], event_id=10),
              InboxItemRow(source_kind="event", source_ref="12", task_id="read"))
    async with client(console_app()) as c:
        response = await c.get("/console/api/tasks/main/read/source")
        assert response.json()["events"] == ["8", "9", "12"]


async def test_source_safe_content_and_unavailable(served, chromium, sqlite_db):
    await add(sqlite_db, task("pair", [{"kind": "event", "ref": "56"}, {"kind": "event", "ref": "57"}]))
    page, _ = await open_console(chromium, served, 375, "#task:main:pair")
    try:
        seen = []

        async def respond(route):
            seen.append(route.request.url)
            if "/57/" in route.request.url:
                return await route.fulfill(status=404, json={"detail": "private"})
            await route.fulfill(json={"source": "Telegram", "at": "2026-11-12T01:20:00Z",
                "text": "<img src=x onerror=alert(1)> javascript:alert(1) https://a:b@example.org",
                "transcript": "Запись", "attachments": [{"name": "Файл.pdf", "size": 1200}]})
            return None

        await page.route("**/api/inbox/*/message", respond)
        await page.locator("[data-key=details] > summary").click()
        source = page.locator(".task-source").first
        await source.locator(":scope > summary").click()
        first = source.get_by_text("Сообщение 1")
        await first.wait_for()
        assert not seen
        await first.click()
        await source.get_by_text("Стенограмма").wait_for()
        assert len(seen) == 1
        assert not await source.locator("img, .source-prose a").count()
        assert await source.locator("a").get_attribute("href") == "api/inbox/56/files/0"
        await source.get_by_text("Сообщение 2").click()
        await source.get_by_text("Повторить").wait_for()
        assert "private" not in await source.inner_text()
    finally:
        await page.context.close()


async def test_author_label_without_technical_metadata(sqlite_db):
    await add(sqlite_db, event(74, source="manual", meta={
        "author_label": "Мария <maria@example.org>", "sender_id": "hidden-id", "account": "private-slot"}))
    async with client(console_app()) as c:
        response = await c.get("/console/api/inbox/74/message")
        assert response.json()["sender"] == "Мария"
        assert not any(value in response.text for value in ("example.org", "hidden-id", "private-slot"))


async def test_origin_gives_only_channel_and_time(sqlite_db, monkeypatch):
    from datetime import datetime

    from vera_shared.db.models_inbox import InboxItemRow

    at = datetime(2026, 12, 23, 9, 58)
    await add(sqlite_db, task("vera-inbox-42"), task("open", [{"kind": "event", "ref": "43"}]), task("plain"),
              task("gone", [{"kind": "event", "ref": "44"}]),
              event(42, at=at, meta={"sender_name": "Анна"}), event(43, at=at, source="gmail"),
              event(44, status="hidden"),
              InboxItemRow(source_kind="event", source_ref="42", personal=None),
              InboxItemRow(source_kind="event", source_ref="43", personal=False))

    async def never(*args, **kwargs):
        raise AssertionError("текст входящего не читается")

    monkeypatch.setattr("vera_shared.inbox.event_repo.events", never)
    path = "/console/api/tasks/main/{}/origin{}"
    async with client(console_app(), signed_in=False) as c:
        assert (await c.get(path.format("plain", ""))).status_code == 401
    async with client(console_app()) as c:
        assert (await c.get(path.format("plain", ""), headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
        assert (await c.get(path.format("missing", ""))).status_code == 404

        async def origin(key, query=""):
            return (await c.get(path.format(key, query))).json()

        hidden = {"state": "hidden", "channel": None, "at": None}
        assert await origin("vera-inbox-42") == {"state": "ready", "channel": "Telegram", "at": "2026-12-23T09:58:00"}
        # Рабочая область: личное или ещё не разобранное входящее даже канала не раскрывает.
        assert await origin("vera-inbox-42", "?area=work") == hidden
        assert (await origin("open", "?area=work"))["channel"] == "Почта · Gmail"
        assert await origin("gone") == hidden
        assert (await origin("plain"))["state"] == "none"
