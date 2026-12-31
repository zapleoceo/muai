"""Доска в Chromium: на карточке четыре вещи, связанные карточки видны меткой и подсветкой (docs/console-board-cards.md)."""
from __future__ import annotations

from datetime import timedelta

import pytest
import test_console_browser as browser
from playwright.async_api import expect
from vera_shared.timeutil import utc_naive_now

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio
PULL = {"repo": "muai", "pr": 1291, "state": "open", "sync": "fresh"}


def _at(**shift) -> str:
    return (utc_naive_now() + timedelta(**shift)).isoformat()


def _person(name: str, model: str) -> dict:
    return {"agent": "claude", "session": name, "account": None, "lease_until": _at(hours=1), "passport": {"name": name, "model": model}}


def _card(key: str, title: str, state: str = "in_progress", **more) -> dict:
    return {"room": "main", "task_id": key, "title": title, "project": "Vera", "area": "personal", "state": state,
            "state_label": "в работе", "age_s": 7200, "created_at": _at(hours=-5), "holder": None, **more}


def _items() -> list[dict]:
    """a ждёт b, у b и c общий PR, d и e выданы вместе, f сама по себе, у g закрытый PR, h взята без метки сессии и давно молчит."""
    return [
        _card("a", "Показать связки карточек на доске", "waiting", created_at=_at(hours=-9), depends_on=["b"],
              holder=_person("Claude, Acer: Пульт", "Claude Opus 5.6"), held_since=_at(hours=-2), remaining_hours=2,
              attention_reason="depends_on=b", waits_for={"kind": "task", "task_id": "b", "task_room": "main", "task_number": 412,
                                                          "task_title": "Отдать зависимости в ответе доски", "task_status": "in_progress"}),
        _card("b", "Отдать зависимости в ответе доски", holder=_person("Codex, Asus: Офис", "GPT-6.1 Sol"), held_since=_at(hours=-1),
              remaining_hours=.5, progress_text="Поле готово, проверяю права доступа.", progress_at=_at(minutes=-12), revisions=[PULL]),
        _card("c", "Собрать выпуск с новой доской", state="unassigned", board_stage="release", state_label="ждёт выпуска",
              board_action={"stage": "release", "role": "CI/CD", "actor": None, "condition": "Дождаться зелёной проверки"},
              progress_text="Сборка идёт, осталась одна проверка.", progress_at=_at(minutes=-3), revisions=[PULL]),
        _card("d", "Перевести отчёт", batch_id="batch-1", holder=_person("Дот", "GPT-6.1 Sol"), held_since=_at(minutes=-20)),
        _card("e", "Описать отчёт", batch_id="batch-1", holder=_person("Дот", "GPT-6.1 Sol"), held_since=_at(minutes=-20)),
        _card("f", "Проверить уведомления", "unassigned", state_label="никто не взял"),
        _card("g", "Починить поиск", "blocked", state_label="заблокирована", attention_reason="Нет доступа к серверу",
              state_since=_at(minutes=-40), revisions=[{**PULL, "state": "closed"}]),
        _card("h", "Включить автовыпуск", "stale_progress", holder={**_person("Claude, Acer: Автовыпуск", "Claude Opus 5.6"), "session": None},
              held_since=_at(hours=-3), attention_reason="Сверь прогресс и доступы.", progress_text="Проверка прошла, жду слияния.",
              progress_at=_at(hours=-1)),
    ]


async def _open(chromium, served, width: int):
    page, errors = await browser.open_console(chromium, served, width)
    await page.route("**/api/queue/board", lambda route: route.fulfill(
        json={"items": _items(), "done_day": {"all": 0}, "completed_count": 0}))
    await page.evaluate("location.hash = '#tasks'")
    await page.reload()
    board = browser.view(page, "tasks").locator(".board")
    await board.locator("[data-task=a]").wait_for()
    return page, board, errors


async def _both_themes(page, name: str) -> None:
    for theme in ("dark", "light"):
        await page.evaluate("dark => document.body.classList.toggle('dark', dark)", theme == "dark")
        await browser.shot(page, f"{name}-{theme}")
    await page.evaluate("document.body.classList.add('dark')")


@pytest.mark.parametrize("width", [375, 1280])
async def test_card_says_four_things(served, chromium, width):
    page, board, errors = await _open(chromium, served, width)
    try:
        for key, who, time, last in (
            ("a", "Claude, Acer: Пульт", "осталось ≈ 2", "Ждёт: закрытия карточки №412"),
            ("b", "Codex, Asus: Офис", "осталось ≈ 0,5", "Поле готово, проверяю права доступа."),
            ("c", "CI/CD", "без оценки", "Сборка идёт, осталась одна проверка."),
            ("d", "Дот", "без оценки", "Отчётов ещё нет"),
            ("f", "Без исполнителя", "Создана ", "никто не взял"),
            ("g", "Без исполнителя", "без оценки", "Нет доступа к серверу"),
            ("h", "Claude, Acer: Автовыпуск", "без оценки", "Проверка прошла, жду слияния."),
        ):
            card = board.locator(f"[data-task={key}]")
            classes = await card.evaluate("node => [...node.children].map(child => child.className)")
            assert classes == ["kheading", "kwho", "ktime", "klast"], key
            await expect(card.locator(".kheading > .title")).to_be_visible()
            await expect(card.locator(".kwho .kname")).to_have_text(who)
            await expect(card.locator(".ktime")).to_contain_text(time)
            await expect(card.locator(".klast > p").first).to_have_text(last)
            wide = await card.evaluate("e => [...e.querySelectorAll('p')].filter(n => !n.matches('.kfoot')).filter(n => n.scrollWidth > n.clientWidth + 1 && getComputedStyle(n).display !== 'inline').map(n => n.className)")
            assert wide == [], key
        assert await browser.no_sideways_scroll(page)
        await _both_themes(page, f"links-board-{width}")
        assert errors == []
    finally:
        await page.context.close()


async def test_links_are_marked_and_lit(served, chromium):
    page, board, errors = await _open(chromium, served, 1280)
    try:
        for key, mark in (("a", "А · 3"), ("b", "А · 3"), ("c", "А · 3"), ("d", "Б · 2"), ("e", "Б · 2")):
            await expect(board.locator(f"[data-task={key}] .klink")).to_have_text(mark)
        for key in ("f", "g"):
            await expect(board.locator(f"[data-task={key}] .klink")).to_have_count(0)

        async def lit() -> dict:
            return await board.evaluate("""node => Object.fromEntries([...node.querySelectorAll('li[data-link]')]
              .map(row => [row.querySelector("[data-task]").dataset.task, row.dataset.link]))""")

        await board.locator("[data-task=b] .title").hover()
        assert await lit() == {"a": "near", "b": "self", "c": "near"}
        await _both_themes(page, "links-lit-1280")
        await board.locator("[data-task=f] .title").hover()
        assert await lit() == {}

        # нажатая метка держит подсветку, карточку не открывает; второе нажатие снимает
        mark = board.locator("[data-task=d] .klink")
        await mark.click()
        await page.mouse.move(2, 2)
        await expect(mark).to_have_attribute("aria-pressed", "true")
        assert await lit() == {"d": "self", "e": "near"}
        assert page.url.endswith("#tasks")
        await mark.press("Enter")
        await page.mouse.move(2, 2)
        await expect(mark).to_have_attribute("aria-pressed", "false")
        assert errors == []
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_open_card_lists_linked_cards(served, chromium, width):
    page, board, errors = await _open(chromium, served, width)
    try:
        async def detail(route):
            card = await (await route.fetch(url=route.request.url.replace("/main/b", "/main/T-held"))).json()
            item = next(i for i in _items() if i["task_id"] == "b")
            linked = [{"room": "main", "task_id": "z", "title": "Описать правила связей", "number": 7, "status": "done", "relation": "needs"},
                      {"room": "main", "task_id": "a", "title": "старое имя", "number": 8, "status": "open", "relation": "blocks"}]
            await route.fulfill(json={**card, "item": {**card["item"], **item, "asks_owner": False, "owner_signal": None, "waits_for": None,
                                                       "next_step": "Отдать доске номера карточек, которых ждёт эта", "attention_reason": None,
                                                       "waiting_until": None},
                                      "questions": [], "linked": linked})

        await page.route("**/api/tasks/main/b", detail)
        await board.locator("[data-task=b] .title").click()
        card = page.locator("[data-card='task:main:b']")
        rows = card.locator(".task-linked li")
        await expect(rows).to_have_count(3)
        texts = [" ".join(text.split()) for text in await rows.all_inner_texts()]
        assert texts == ["Описать правила связей готово · блокирует эту карточку Убрать",
                         "Показать связки карточек на доске ждёт · ждёт эту карточку Убрать",
                         "Собрать выпуск с новой доской никто не взял · общий PR muai #1291"]
        await expect(card.locator("[data-key=details]")).not_to_have_attribute("open", "")
        assert await browser.no_sideways_scroll(page)
        await _both_themes(page, f"links-card-{width}")
        await rows.nth(1).get_by_role("link").click()
        await expect(page.locator("[data-card='task:main:a']")).to_be_visible()
        assert [e for e in errors if "404" not in e] == []
    finally:
        await page.context.close()
