"""Column titles tell the shortest and the longest time left, from the data the cards already have."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
import test_console_browser as browser
from dashboard.console.pages import STATIC_VERSION
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


def _item(key: str, project: str = "Demo", **more) -> dict:
    return {"room": "main", "task_id": key, "title": f"Проверка {key}", "area": "work", "state": "in_progress",
            "state_label": "в работе", "age_s": 30, "project": project, **more}


def _wait(key: str, left: timedelta | None, **more) -> dict:
    until = None if left is None else (NOW + left).replace(tzinfo=None).isoformat()
    return _item(key, state="waiting", state_label="ждёт до срока", **{"waiting_until": until, "wait_elapsed": False, **more})


async def test_words_of_a_range(served, chromium) -> None:
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        found = await page.evaluate("""async () => {
          const {RANGES} = await import('./static/js/views/column-time.js');
          const now = Date.parse('2026-12-25T12:00:00Z');
          const work = (...hours) => RANGES.work(hours.map(h => ({
            remaining_hours: h, forecast_at: h == null ? null : new Date(now + h * 3600000).toISOString(),
          })), now);
          const waiting = (...minutes) => RANGES.waiting(minutes.map(m => (
            {waiting_until: m === null ? null : new Date(now + m * 60000).toISOString().slice(0, -1)})), now);
          return {
            work: [work(), work(null, undefined), work(2), work(2, null, .25), work(1.5, 30), work(2, 2), work(0, 2), work(.001)],
            waiting: [waiting(), waiting(null), waiting(10), waiting(4320, null, 10), waiting(-5), waiting(-5, -90),
              waiting(-5, 180), waiting(.5)],
          };
        }""")
        plain = {name: [text.replace("\u00a0", " ") for text in texts] for name, texts in found.items()}
        assert plain["work"] == ["", "", "(2 ч)", "(15 мин — 2 ч)", "(1,5 ч — 30 ч)", "(2 ч)", "(сейчас — 2 ч)", "(1 мин)"]
        assert plain["waiting"] == ["", "", "(10 мин)", "(10 мин — 3 дн)", "(сейчас)", "(сейчас)", "(сейчас — 3 ч)", "(1 мин)"]
        assert errors == []
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280, 1363])
async def test_titles_follow_the_board(served, chromium, width, monkeypatch) -> None:
    monkeypatch.setitem(browser.WIDTHS, 1363, 800)
    page, errors = await browser.open_console(chromium, served, width)
    short = _item("w-1", remaining_hours=.25, forecast_at=(NOW + timedelta(minutes=15, seconds=30)).isoformat())
    long = _item("w-2", "Other", remaining_hours=2, forecast_at=(NOW + timedelta(hours=2)).isoformat())
    soon = _wait("t-1", timedelta(minutes=10, seconds=30), board_stage="waiting",
                 attention_reason="Проверки GitHub", waits_for={"kind": "time"})
    late = _wait("t-2", timedelta(days=3, hours=1), project="Other")
    owner = _item("t-owner", state="needs_owner", board_stage="me", owner_signal="question",
                  attention_reason="Какой домен использовать?")
    data = {"items": [short, long, _item("w-3", remaining_hours=88), soon, late, owner]}
    calls: list[str] = []

    async def board(route):
        await route.fulfill(json={**data, "done_day": {"all": 0}, "completed_count": 0})

    try:
        await page.clock.install(time=NOW)
        await page.route("**/api/queue/board", board)
        await page.route("**/api/office-projects", lambda route: route.fulfill(json={"projects": []}))
        await page.goto(f"{served}/console/#tasks")
        await page.reload()
        root = browser.view(page, "tasks")

        async def shows(column: str, title: str, count: int) -> None:
            head = root.locator(f"[data-column={column}] .kcol-head")
            await expect(head.locator("> span").first).to_have_text(title)
            await expect(head.locator(".count")).to_have_text(str(count))

        async def reread(*items: dict) -> None:
            data["items"] = list(items)
            await page.evaluate(
                f"async () => (await import('/console/static/{STATIC_VERSION}/js/store.js')).store.refresh('tasks')")

        await shows("work", "В работе (15 мин — 2 ч)", 3)
        await shows("waiting", "Ждут (10 мин — 3 дн)", 3)
        await expect(root.locator("[data-column=me]")).to_have_count(0)
        roles = {"new": "PM", "work": "профильный исполнитель", "check": "исполнитель", "release": "CI/CD",
                 "waiting": "PM", "stuck": "PM", "paused": "владелец"}
        for column, role in roles.items():
            await expect(root.locator(f"[data-column={column}] .kcol-role")).to_have_text("Роль: " + role)
        hints = {
            "work": "Профильный исполнитель ведёт работу при поддержке PM.",
            "release": "Выпуск идёт сам после зелёного полного CI. PM следит за выкладкой.",
            "paused": "Решение принимает владелец, PM сопровождает.",
        }
        for column, hint in hints.items():
            region = root.locator(f"[data-column={column}]")
            await expect(region).to_have_accessible_description(hint)
            await expect(region.locator(".kcol-role")).to_have_attribute("title", hint)
        release_head = root.locator("[data-column=release] .kcol-head")
        release_detail = release_head.locator(".kcol-role-detail")
        await expect(release_detail).to_have_text(
            "Сам после зелёного CI\nPM следит за выкладкой", use_inner_text=True)
        await release_detail.scroll_into_view_if_needed()
        await expect(release_detail).to_be_in_viewport()
        await expect(release_detail).to_be_visible()
        await expect(root.locator("[data-column=done] .kcol-role")).to_have_count(0)
        wait = root.locator("[data-column=waiting]")
        await expect(wait.locator("[data-task=t-1] .klast")).to_contain_text("Ждёт: Проверки GitHub")
        await expect(wait.locator("[data-task=t-1] .ktime")).to_contain_text("до ")
        await expect(wait.locator("[data-task=t-owner] .klast")).to_contain_text("ответа Дмитрия")
        for column in ("new", "stuck", "done"):
            await expect(root.locator(f"[data-column={column}] .kcol-range")).to_have_count(0)
        columns = await root.locator(".board > .kcol").evaluate_all("""nodes => nodes.map(node => {
          const {top, left, right} = node.getBoundingClientRect();
          return {top, left, right};
        })""")
        live, archive = columns[:-1], columns[-1]
        assert len(live) == 7
        assert archive["top"] > max(col["top"] for col in live)
        assert archive["left"] == pytest.approx(live[0]["left"], abs=1)
        if width >= 1280:
            assert all(col["top"] == live[0]["top"] for col in live)
            assert archive["right"] == pytest.approx(live[-1]["right"], abs=1)
            positions = await root.locator(".board > .kcol:not([data-column=done])").evaluate_all("""nodes =>
              nodes.map(node => {
                const head = node.querySelector('.kcol-head'), title = head.firstElementChild,
                      count = head.querySelector('.count');
                return {top: node.querySelector('.kcards').getBoundingClientRect().top,
                  title: title.getBoundingClientRect().top, count: count.getBoundingClientRect().top};
              })""")
            assert all(pos["top"] == pytest.approx(positions[0]["top"], abs=1) for pos in positions)
            assert all(pos["title"] == pytest.approx(pos["count"], abs=1) for pos in positions)
            if width == 1363:
                assert await root.locator(".board").evaluate("""board => {
                  const box = document.createElement('div');
                  box.style.cssText = 'width:860.5px;container-type:inline-size';
                  board.before(box);
                  box.append(board);
                  const columns = [...board.querySelectorAll('.kcol:not([data-column=done])')];
                  const tops = columns.map(c => c.querySelector('.kcards').getBoundingClientRect().top);
                  const result = getComputedStyle(board).gridTemplateColumns.split(' ').length === 7
                    && tops.every(top => Math.abs(top - tops[0]) <= 1);
                  box.before(board);
                  box.remove();
                  return result;
                }""")
        else:
            assert all(first["top"] < second["top"] for first, second in zip(live[:-1], live[1:], strict=True))
        for head in await root.locator(".kcol-head").all():
            assert await head.evaluate("""node => node.scrollWidth <= node.clientWidth
              && [...node.children].every(c => c.getBoundingClientRect().right <= node.getBoundingClientRect().right + 1)""")
        assert await browser.no_sideways_scroll(page)
        await root.locator("[data-column=waiting]").scroll_into_view_if_needed()
        await browser.shot(page, f"{width}-column-time")

        page.on("request", lambda request: calls.append(request.url) if "/api/queue/" in request.url else None)
        await page.clock.fast_forward(5 * 60_000)  # the time goes by, the board is the same
        await shows("waiting", "Ждут (5 мин — 3 дн)", 3)
        await page.clock.fast_forward(7 * 60_000)
        await shows("waiting", "Ждут (сейчас — 3 дн)", 3)

        await reread(short, long, _item("w-4", remaining_hours=5, forecast_at=(NOW + timedelta(hours=5)).isoformat()), soon)
        await shows("work", "В работе (3 мин — 4,8 ч)", 3)
        await shows("waiting", "Ждут (сейчас)", 1)
        await reread(_item("w-3"), _wait("t-3", None))
        await shows("work", "В работе", 2)
        await shows("waiting", "Ждут", 0)
        await reread()
        await shows("work", "В работе", 0)
        await page.wait_for_load_state("networkidle")
        calls.clear()
        for _ in range(3):
            await page.clock.run_for(30_000)
            await asyncio.sleep(0.3)
        assert len(calls) == 1, calls  # без сигналов открытая доска читается раз в полторы минуты
        assert errors == []
    finally:
        await page.context.close()
