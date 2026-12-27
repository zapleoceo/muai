"""Экран «Запросы» Брокера: список по таймеру читается раз в 5 с только на первой странице с сортировкой по времени."""
from __future__ import annotations

import asyncio
from urllib.parse import parse_qs, urlsplit

import pytest
import test_console_browser as shared

served = shared.served
chromium = shared.chromium
pytestmark = pytest.mark.asyncio

ROW = {"ref": "job-4", "request_id": "job-4", "state": "ok", "project": "vera",
       "provider": "codex-sub", "model": "test-model", "kind": "job",
       "created_at": "2026-12-10T10:00:00", "cost_usd": 0}


async def test_other_page_and_other_sort_are_read_every_20_seconds(served, chromium, sqlite_db):
    """Сломать: в requestReads (broker-requests-reads.js) заменить `20_000` в `cadence` на `interval`;
    по отдельности условия `s.page === 0`, `s.sort === "time"`, `s.dir === "desc"` ловят шаги ниже:
    страница, другой столбец, обратный порядок времени."""
    page, errors = await shared.open_console(chromium, served, 1280, "#broker-requests")
    lists: list[tuple[str, str, str]] = []

    async def data(route):
        url = urlsplit(route.request.url)
        path = url.path.removeprefix("/console/api/studio/broker/")
        if path == "requests":
            query = parse_qs(url.query)
            lists.append((query.get("page", ["0"])[0], query["sort"][0], query["dir"][0]))
            await route.fulfill(json={"items": [ROW], "next_page": None if "page" in query else 1})
        elif path == "requests/queue":
            await route.fulfill(json={"by_status": {"pending": 0, "running": 0}})
        else:
            await route.fallback()

    async def tick() -> None:
        """Часы страницы идут только вперёд на 5 с; ответ, если бы чтение ушло, успевает дойти."""
        await page.clock.fast_forward(5_000)
        await asyncio.sleep(0.4)

    async def read_after(action, expected: tuple[str, str, str]) -> None:
        async with shared.answers(page, ["studio/broker/requests"]):
            await action()
        assert lists[-1] == expected
        mark = len(lists)
        for _ in range(3):  # 15 с
            await tick()
            assert len(lists) == mark
        async with shared.answers(page, ["studio/broker/requests"]):
            await page.clock.fast_forward(5_000)  # 20 с
        assert len(lists) == mark + 1

    try:
        await page.clock.install()
        await page.route("**/console/api/studio/broker/**", data)
        await page.reload()
        table = page.get_by_role("table", name="Запросы Брокера")
        await table.get_by_role("button", name="job-4", exact=True).wait_for()

        # Первая страница, время по убыванию: каждые 5 с.
        before = len(lists)
        for _ in range(2):
            async with shared.answers(page, ["studio/broker/requests"]):
                await page.clock.fast_forward(5_000)
        assert len(lists) == before + 2

        await read_after(page.get_by_role("button", name="Следующая страница").click, ("1", "time", "desc"))
        async def sort_by(name: str, direction: str) -> None:
            await table.get_by_role("button", name=name, exact=True).click()
            menu = page.get_by_role("dialog", name=name, exact=True)
            await menu.get_by_role("button", name=direction).click()

        await read_after(lambda: sort_by("Проект", "По убыванию ↓"), ("0", "project", "desc"))
        async with shared.answers(page, ["studio/broker/requests"]):
            await sort_by("Время", "По убыванию ↓")
        await read_after(lambda: sort_by("Время", "По возрастанию ↑"), ("0", "time", "asc"))
        assert not errors
    finally:
        await page.context.close()
