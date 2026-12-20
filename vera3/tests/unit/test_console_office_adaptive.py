"""The Office takes its width from the application window, including the inspector."""

import os
import re
from pathlib import Path

import pytest
import test_console_browser as browser
from test_console_live_store_browser import inbox_rows, new_page, task

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio

TITLES = [
    "Согласовать сроки запуска",
    "Обновить инструкцию для команды",
    "Проверить доступ к отчётам",
    "Починить загрузку архива",
    "Подготовить отчёт о расходах",
    "Сверить результаты проверки",
    "Выбрать время встречи",
    "Обновить расписание",
    "Подготовить материалы к встрече",
]


async def fixtures(context, clarifications=None):
    projects = [
        {
            "key": key,
            "label": label,
            "area": area,
            "aliases": [],
            "active": n + 1,
            "description": "Входящие, задачи, сотрудники и рабочие процессы команды.",
            "rules": {
                key: "Перед созданием задачи проверь, нет ли открытого поручения по тому же вопросу."
            },
        }
        for n, (key, label, area) in enumerate(
            [
                ("office", "Офис", "personal"),
                ("vera", "Вера", "personal"),
                ("academy", "Академия", "personal"),
                ("itstep", "IT STEP", "work"),
                ("sim", "SIM", "work"),
            ]
        )
    ]
    await context.route(
        "**/api/office-projects", lambda r: r.fulfill(json={"projects": projects})
    )
    board = [
        task(
            n,
            title=title,
            state=state,
            asks_owner=state == "needs_owner",
            project=["Офис", "Вера", "IT STEP"][n % 3],
            task_id="T-held" if n == 0 else f"T-{n}",
        )
        for n, (title, state) in enumerate(
            zip(
                TITLES,
                [
                    "needs_owner",
                    "unassigned",
                    "in_progress",
                    "blocked",
                    "in_progress",
                    "unassigned",
                    "needs_owner",
                    "in_progress",
                    "unassigned",
                ],
                strict=True,
            )
        )
    ]
    await context.route(
        "**/api/queue/board",
        lambda r: r.fulfill(
            json={
                "items": board,
                "cursor": 10,
                "completed_count": 2,
                "done_day": {"all": 2},
                "done_projects": {},
            }
        ),
    )

    async def card(route):
        response = await route.fetch()
        data = await response.json()
        data["item"].update(
            title=TITLES[0],
            project="Офис",
            age_s=600,
            holder=None,
            progress_text="Материалы готовы.",
            progress_age_s=90,
            next_step="Обновить календарь после согласования.",
        )
        for entry in data["questions"]:
            if entry["status"] == "open":
                entry["question"] = "Подойдёт запуск в пятницу?"
        data["events"] = [
            {"id": 1, "at": "2026-12-18T09:00:00", "kind": "created", "text": TITLES[0]}
        ]
        await route.fulfill(json=data)

    await context.route("**/api/tasks/main/T-held", card)
    rows = [
        {
            **row,
            "event_number": str(1023 - n),
            "title": TITLES[n],
            "id": str(1023 - n),
            "project": "Офис",
            "text": "Проверить документы",
            "source": ["telegram", "gmail"][n % 2],
            "reason": "Нужна проверка исполнителя",
        }
        for n, row in enumerate(inbox_rows()[: len(TITLES)])
    ]
    await context.route(
        re.compile(r"/console/api/inbox(\?|$)"),
        lambda r: r.fulfill(
            json={
                "items": rows,
                "counts": {
                    "open": 9,
                    "action": 9,
                    "pending": 0,
                    "unclaimed": 3,
                    "working": 3,
                    "waiting": 2,
                    "stuck": 1,
                },
                "sources": [
                    {"id": "telegram", "title": "Telegram"},
                    {"id": "gmail", "title": "Почта"},
                ],
                "owners": {},
                "projects": ["Офис", "Вера"],
                "next": None,
                "automation": {"enabled": True},
                "sla": {
                    "total": 20,
                    "decided": 20,
                    "in_time_share": 0.95,
                    "target_ms": 15000,
                    "median_ms": 1200,
                },
                "clarifications": clarifications
                if clarifications is not None
                else [
                    {"event_id": str(n), "question": "Какой срок согласовать?"}
                    for n in range(3, 6)
                ],
            }
        ),
    )


async def check(page, width, screen):
    await page.mouse.move(0, 0)
    await page.evaluate("document.fonts.ready")
    await page.evaluate(
        "new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))"
    )
    if folder := os.environ.get("OFFICE_SHOTS"):
        path = Path(folder)
        path.mkdir(parents=True, exist_ok=True)
        await page.screenshot(path=path / f"{screen}-{width}.png")
    sizes = await page.evaluate("""() => [...document.querySelectorAll(
      '.frame > .content, .inspector[open], .inspector[open] > .body, .inbox-screen, .board, .pr-layout, .kcard, .inbox-header'
    )].filter(n => n.clientWidth && n.scrollWidth > n.clientWidth + 2).map(n => [n.className,n.clientWidth,n.scrollWidth])""")
    assert not sizes, (screen, width, sizes)


@pytest.mark.parametrize(
    "width,height", [(320, 680), (375, 812), (768, 1024), (1280, 850), (1536, 940)]
)
async def test_office_window(chromium, served, width, height):
    context, page, problems = await new_page(chromium, served, 375)
    try:
        await page.set_viewport_size({"width": width, "height": height})
        await fixtures(context)
        await page.goto(f"{served}/console/#inbox")
        app = browser.window(page, "office")
        await app.locator(".inbox-item").first.wait_for()
        await check(page, width, "inbox")
        await app.get_by_role("button", name="Фильтры", exact=True).click()
        await check(page, width, "filters")
        await page.evaluate("location.hash='inbox:4'")
        await app.locator('.inbox-questions [data-event="4"] textarea').wait_for()
        await page.evaluate("location.hash='projects'")
        await app.locator(".pr-form").wait_for()
        await check(page, width, "projects")
        await page.evaluate("location.hash='tasks'")
        await app.locator(".kcard").first.wait_for()
        await check(page, width, "tasks")
        await app.locator("[data-task='T-held']").press("Enter")
        await app.locator(".inspector[open] .task-head").wait_for()
        await app.get_by_text("Подойдёт запуск в пятницу?", exact=True).wait_for()
        await check(page, width, "detail")
        assert not problems
    finally:
        await context.close()
