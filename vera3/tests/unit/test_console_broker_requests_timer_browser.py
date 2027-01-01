"""Экран «Запросы» Брокера: сколько чтений уходит по таймеру."""
from __future__ import annotations

import asyncio
from collections import Counter
from urllib.parse import urlsplit

import pytest
import test_console_browser as shared

served = shared.served
chromium = shared.chromium
pytestmark = pytest.mark.asyncio

ROW = {"ref": "job-4", "request_id": "job-4", "state": "running", "project": "vera",
       "provider": "codex-sub", "model": "test-model", "kind": "job",
       "created_at": "2026-12-10T10:00:00", "cost_usd": 0}
DETAIL = "requests/job-4"
JOB_STATUS = {"running": "running", "pending": "pending", "ok": "done", "failed": "error", "cancelled": "cancelled"}


async def quiet() -> None:
    """Ответ на чтение, если бы оно ушло, успевает дойти до счётчика."""
    await asyncio.sleep(0.4)


async def test_request_state_module(served, chromium, sqlite_db):
    page, errors = await shared.open_console(chromium, served, 1280, "#summary")
    result = await page.evaluate("""async () => {
      const {requestSettled} = await import('./static/js/views/broker-request-state.js');
      const read = (state, job) => requestSettled({summary: {state}, job, attempts: []});
      return [read("pending"), read("running"), read(undefined), read("unknown"),
              read("ok"), read("failed"), read("error"), read("cancelled"),
              read("ok", {status: "done"}), read("ok", {status: "running"}), read("failed", {status: "error"}),
              requestSettled(null)];
    }""")
    assert result == [False, False, False, False, True, True, True, True, True, False, True, False]
    assert not errors
    await page.context.close()


async def test_request_timer_reads_only_what_can_change(served, chromium, sqlite_db):
    page, errors = await shared.open_console(chromium, served, 1280, "#broker-requests")
    states = {"job-4": "running", "job-5": "ok"}
    reads: Counter[str] = Counter()
    queue_ticks: list[int] = []
    ticks = [0]

    def screen_reads() -> int:
        """Только чтения экрана запросов: рабочий стол после закрытия окна читает своё."""
        return sum(count for path, count in reads.items() if path.startswith("requests"))

    def row(ref: str) -> dict:
        return {**ROW, "ref": ref, "request_id": ref, "state": states[ref]}

    async def data(route):
        path = urlsplit(route.request.url).path.removeprefix("/console/api/studio/broker/")
        reads[path] += 1
        if path == "requests":
            result = {"items": [row("job-5"), row("job-4")], "next_page": None}
        elif path.startswith("requests/job-"):
            ref = path.removeprefix("requests/")
            result = {"summary": row(ref), "job": {"id": 4, "status": JOB_STATUS[states[ref]], "retry_count": 0},
                      "attempts": []}
        elif path == "requests/queue":
            queue_ticks.append(ticks[0])
            result = {"by_status": {"pending": 0, "running": 1}}
        else:
            await route.fallback()  # остальное Брокера — общие ответы тестов пульта
            return
        await route.fulfill(json=result)

    async def tick(*paths: str) -> None:
        ticks[0] += 1
        async with shared.answers(page, [f"studio/broker/{path}" for path in paths]):
            await page.clock.fast_forward(5_000)

    await page.clock.install()
    await page.route("**/console/api/studio/broker/**", data)
    await page.reload()
    table = page.get_by_role("table", name="Запросы Брокера")
    async with shared.answers(page, [f"studio/broker/{DETAIL}"]):
        await table.get_by_role("button", name="job-4", exact=True).click()
    drawer = page.get_by_role("complementary", name="job-4")
    await drawer.get_by_text("В работе").wait_for()

    # В работе: карточка читается на каждом тике, как раньше.
    before = reads[DETAIL]
    for _ in range(3):
        await tick("requests", DETAIL)
    assert reads[DETAIL] == before + 3

    # Очередь: не чаще раза в 15 с (каждый третий тик по 5 с).
    for _ in range(6):
        await tick("requests")
    assert len(queue_ticks) >= 3
    assert all(later - earlier >= 3 for earlier, later in zip(queue_ticks, queue_ticks[1:]))

    # Завершилась: последнее чтение показывает итог, дальше таймер карточку не читает.
    states["job-4"] = "ok"
    before = reads[DETAIL]
    await tick("requests", DETAIL)
    await drawer.get_by_text("Успешно").wait_for()
    await quiet()
    finished = reads[DETAIL]
    assert finished - before <= 2  # чтение тика и, если строка списка изменилась, ещё одно
    for _ in range(4):
        await tick("requests")
    await quiet()
    assert reads[DETAIL] == finished

    # Ручное обновление читает всегда.
    async with shared.answers(page, ["studio/broker/requests", f"studio/broker/{DETAIL}"]):
        await page.get_by_role("button", name="Обновить запросы").click()
    await quiet()
    assert reads[DETAIL] == finished + 1

    # Другая запись читается при открытии, даже завершённая; таймер её потом не трогает.
    async with shared.answers(page, ["studio/broker/requests/job-5"]):
        await table.get_by_role("button", name="job-5", exact=True).click()
    await page.get_by_role("complementary", name="job-5").get_by_text("Успешно").wait_for()
    for _ in range(2):
        await tick("requests")
    await quiet()
    assert reads["requests/job-5"] == 1
    async with shared.answers(page, [f"studio/broker/{DETAIL}"]):
        await table.get_by_role("button", name="job-4", exact=True).click()
    assert reads[DETAIL] == finished + 2

    # Скрытая вкладка: по таймеру ни одного чтения.
    await page.evaluate("""() => {
      Object.defineProperty(document, 'hidden', {configurable: true, get: () => true});
      document.dispatchEvent(new Event('visibilitychange'));
    }""")
    total = screen_reads()
    for _ in range(4):
        ticks[0] += 1
        await page.clock.fast_forward(5_000)
    await quiet()
    assert screen_reads() == total
    await page.evaluate("() => { delete document.hidden; document.dispatchEvent(new Event('visibilitychange')); }")
    await tick("requests")

    # Окно закрыто: таймер остановлен.
    await shared.window(page, "broker").get_by_role("button", name="Закрыть", exact=True).click()
    await shared.window(page, "broker").wait_for(state="detached")
    await quiet()
    total = screen_reads()
    for _ in range(4):
        ticks[0] += 1
        await page.clock.fast_forward(5_000)
    await quiet()
    assert screen_reads() == total
    assert not errors
    await page.context.close()


async def test_late_queue_answer_does_not_replace_newer(served, chromium, sqlite_db):
    page, errors = await shared.open_console(chromium, served, 1280, "#broker-requests")
    queue_calls = 0
    release = asyncio.Event()

    async def data(route):
        nonlocal queue_calls
        path = urlsplit(route.request.url).path.removeprefix("/console/api/studio/broker/")
        if path == "requests":
            await route.fulfill(json={"items": [ROW], "next_page": None})
            return
        if path != "requests/queue":
            await route.fallback()
            return
        queue_calls += 1
        if queue_calls == 1:
            await release.wait()
            await route.fulfill(json={"by_status": {"pending": 9, "running": 0}})
        else:
            await route.fulfill(json={"by_status": {"pending": 5, "running": 0}})

    await page.clock.install()
    await page.route("**/console/api/studio/broker/**", data)
    await page.reload()
    await page.get_by_role("button", name="job-4", exact=True).wait_for()
    for _ in range(4):
        async with shared.answers(page, ["studio/broker/requests"]):
            await page.clock.fast_forward(5_000)
    fresh = page.get_by_role("button", name="В очереди · 5")
    await fresh.wait_for()
    assert queue_calls == 2
    async with page.expect_response(lambda r: r.url.endswith("/requests/queue")):
        release.set()
    await quiet()
    assert await fresh.is_visible()
    assert await page.get_by_role("button", name="В очереди · 9").count() == 0
    assert not errors
    await page.context.close()
