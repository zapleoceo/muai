"""The editor sees the source pages and the delivery state; nothing outside the publisher list is opened."""
from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from dashboard.console.department import editor_brief, factories, public_news
from dashboard.console.studio_team import state as st
from editor_kit import CAPTION, EDITION, PLANNED, install
from vera_shared.beer_ai import CHANNEL, caption_problem, post_key
from vera_shared.db import beer_ai_delivery

pytestmark = pytest.mark.asyncio
PAGE = ("<html><head><title>Launch &amp; more</title></head><body><nav>Menu</nav><article><script>x()</script>"
        "<h1>Launch</h1><p>It ships today.</p></article></body></html>")


def item(url: str, source: str = "publisher") -> dict:
    return {"title": "Launch", "url": url, "source": source}


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> dict:
    state: dict = {"items": [], "pages": {}, "asked": []}

    async def found(_at: object) -> dict:
        return {"edition": EDITION, "items": state["items"], "unavailable": []}

    def respond(request: httpx.Request) -> httpx.Response:
        address = str(request.url.copy_with(fragment=None))
        state["asked"].append(address)
        reply = state["pages"].get(address)
        if reply is None:
            raise httpx.ConnectError("down")
        return reply

    client = httpx.AsyncClient
    monkeypatch.setattr(public_news, "search", found)
    monkeypatch.setattr(editor_brief.httpx, "AsyncClient",
                        lambda **kw: client(**kw, transport=httpx.MockTransport(respond)))
    return state


async def pages(web: dict, *items: dict) -> list[dict]:
    web["items"] = list(items)
    return [row["page"] for row in (await editor_brief.search(PLANNED))["items"]]


async def test_page_gives_its_own_title_and_text(sqlite_db, monkeypatch, web):
    install(monkeypatch)
    web["pages"]["https://openai.com/a"] = httpx.Response(200, text=PAGE)
    assert await pages(web, item("https://openai.com/a")) == [
        {"title": "Launch & more", "text": "Launch It ships today."}]


async def test_long_page_is_cut(sqlite_db, monkeypatch, web):
    install(monkeypatch)
    web["pages"]["https://openai.com/a"] = httpx.Response(200, text="<main>" + "слово " * 5000)
    [page] = await pages(web, item("https://openai.com/a"))
    assert len(page["text"]) == editor_brief.TEXT_LIMIT


async def test_changelog_link_reads_its_own_section(sqlite_db, monkeypatch, web):
    install(monkeypatch)
    url = "https://code.claude.com/docs/en/changelog"
    web["pages"][url] = httpx.Response(200, text='<h2 id="2-1-9">New</h2><h2 id="2-1-8">Old</h2><p>Fix</p>')
    first, missing = await pages(web, item(url + "#2-1-8"), item(url + "#2-1-7"))
    assert first["text"] == "Old Fix"
    assert missing == {"error": "на странице нет раздела из ссылки"}


async def test_unreadable_pages_do_not_hide_the_news(sqlite_db, monkeypatch, web):
    install(monkeypatch)
    web["pages"] |= {"https://openai.com/gone": httpx.Response(404), "https://openai.com/empty": httpx.Response(200)}
    found = await pages(web, *(item(f"https://openai.com/{name}") for name in ("gone", "empty", "down")))
    assert [page["error"] for page in found] == ["сайт ответил 404", "на странице нет текста", "страница не открылась"]


@pytest.mark.parametrize("target", ["http://openai.com/b", "https://127.0.0.1/b", "https://example.com/b"])
async def test_redirect_away_from_the_publisher_is_not_followed(sqlite_db, monkeypatch, web, target):
    install(monkeypatch)
    web["pages"]["https://openai.com/a"] = httpx.Response(302, headers={"location": target})
    assert await pages(web, item("https://openai.com/a")) == [{"error": "адрес ведёт на другой сайт"}]
    assert web["asked"] == ["https://openai.com/a"]


async def test_redirect_inside_the_list_works_and_a_loop_ends(sqlite_db, monkeypatch, web):
    install(monkeypatch)
    web["pages"] |= {"https://openai.com/a": httpx.Response(301, headers={"location": "/b"}),
                     "https://openai.com/b": httpx.Response(200, text=PAGE),
                     "https://openai.com/loop": httpx.Response(302, headers={"location": "/loop"})}
    good, loop = await pages(web, item("https://openai.com/a"), item("https://openai.com/loop"))
    assert good["title"] == "Launch & more" and loop == {"error": "слишком много переадресаций"}


async def test_discovered_site_is_never_opened(sqlite_db, monkeypatch, web):
    install(monkeypatch)
    [page] = await pages(web, item("https://example.com/a", "discovery"))
    assert "error" in page and web["asked"] == []


async def test_status_before_any_delivery(sqlite_db, monkeypatch):
    install(monkeypatch)
    found = await editor_brief.status(PLANNED)
    assert found["edition"] == EDITION and found["cover"] == "none" and found["posting_time"] is True
    assert found["window"] == {"from": "2026-12-19T11:00:00+07:00", "to": "2026-12-26T11:00:00+07:00"}
    assert found["posts"] == [
        {"target": target, "configured": True, "state": "none", "already_sent": False} for target in (CHANNEL, "owner")]


@pytest.mark.parametrize(("state", "sent"), [("sent", True), ("unconfirmed", False), ("queued", False)])
async def test_status_shows_the_saved_post_of_this_week_only(sqlite_db, monkeypatch, state, sent):
    install(monkeypatch)
    for edition, saved in ((EDITION, state), ("2026-12-19", "sent")):
        await st.put("editor_post", post_key(edition, CHANNEL), {
            "edition": edition, "target": CHANNEL, "caption": CAPTION, "state": saved, "receipt": {"message_id": 7}})
    channel, owner = (await editor_brief.status(PLANNED))["posts"]
    assert (channel["state"], channel["already_sent"], channel["receipt"]) == (state, sent, {"message_id": 7})
    assert owner["state"] == "none" and CAPTION not in str(channel)


@pytest.mark.parametrize("now", ["2026-12-26T17:00:00+00:00", "2027-01-02T05:00:00+00:00"])
async def test_status_after_the_allowed_time_and_without_a_channel(sqlite_db, monkeypatch, now):
    install(monkeypatch, now)
    monkeypatch.delenv("BEER_AI_CHANNEL_ID")
    found = await editor_brief.status(PLANNED)
    assert found["posting_time"] is False and found["posts"][0]["configured"] is False


async def test_granted_search_carries_pages_and_delivery(sqlite_db, monkeypatch, web):
    install(monkeypatch)
    web["items"] = [item("https://openai.com/a")]
    web["pages"]["https://openai.com/a"] = httpx.Response(200, text=PAGE)
    found = await factories.execute("editor.public_search", {}, "r", scheduled_at=PLANNED)
    assert found["items"][0]["page"]["title"] == "Launch & more"
    assert [post["target"] for post in found["delivery"]["posts"]] == [CHANNEL, "owner"]


async def test_caption_limit_counts_utf16_units():
    link = "[OpenAI](https://openai.com/a)"
    assert caption_problem("😀" * 508 + " " + "a" + link) is None  # 1016 + 2 + 6 = 1024
    assert "1025" in (caption_problem("😀" * 508 + " " + "ab" + link) or "")


async def test_daily_granted_search_opens_verified_daily_feed_and_shows_24h_window(sqlite_db, monkeypatch, web):
    monkeypatch.setenv("BEER_AI_DAILY_EDITION", "on")
    install(monkeypatch)
    url = "https://www.neowin.net/news/ai"
    web["items"] = [item(url, "reporting"), item("https://example.com/a", "discovery")]
    web["pages"][url] = httpx.Response(200, text=PAGE)
    found = await factories.execute("editor.public_search", {}, "daily", scheduled_at=PLANNED)
    assert found["items"][0]["page"]["title"] == "Launch & more"
    assert "error" in found["items"][1]["page"] and web["asked"] == [url]
    delivery = found["delivery"]
    assert delivery["cadence"] == "daily" and delivery["posting_time"] and not delivery["daily_channel_occupied"]
    assert delivery["window"] == {"from": "2026-12-25T11:00:00+07:00", "to": "2026-12-26T11:00:00+07:00"}
    assert "не публикуй" in delivery["rule"]


async def test_daily_brief_reports_civil_day_occupied_and_does_not_revive_old_slot(sqlite_db, monkeypatch):
    monkeypatch.setenv("BEER_AI_DAILY_EDITION", "on")
    install(monkeypatch)
    # Yesterday's late edition was reserved on today's actual civil day.
    assert await beer_ai_delivery.reserve("2026-12-25", "prior-pending", PLANNED - timedelta(hours=2))
    delivery = await editor_brief.status(PLANNED)
    assert delivery["daily_channel_occupied"] and not delivery["posting_time"]
    stale = await editor_brief.status(PLANNED - timedelta(days=2))
    assert not stale["posting_time"] and stale["edition"] == "2026-12-24"


async def test_weekly_brief_does_not_fetch_new_daily_hosts(sqlite_db, monkeypatch, web):
    install(monkeypatch)
    url = "https://www.neowin.net/news/ai"
    web["pages"][url] = httpx.Response(200, text=PAGE)
    assert await pages(web, item(url, "reporting")) == [{"error": "адрес ведёт на другой сайт"}]
    assert not web["asked"]
