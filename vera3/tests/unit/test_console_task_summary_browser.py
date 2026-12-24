"""Верх карточки задачи: одна строка состояния, путь по журналу, время полосой и люди без повторов."""
from __future__ import annotations

from datetime import timedelta

import pytest
import test_console_browser as browser
from playwright.async_api import expect
from vera_shared.room import tasks
from vera_shared.timeutil import utc_naive_now

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio
KEY = "main/T-held"
TEAM = ["PM_Astra_Acer", "Codex_Asus", "Codex_Acer", "Claude_Asus", "Site_Preview", "Site_Build", "Sol_Review", "Duet_Night"]
LONG = ("Собрана страница, проверены телефон и компьютер, исправлены отступы и подписи, загружены новые фотографии. "
        "Осталось подключить адрес и убедиться, что форма отправляет заявку на почту.")


def _at(**shift) -> str:
    return (utc_naive_now() + timedelta(**shift)).isoformat()


def _event(ident: int, kind: str, agent: str = "claude", text: str | None = None, **data) -> dict:
    return {"id": ident, "at": _at(minutes=ident - 60), "kind": kind, "agent": agent, "text": text, "data": data or None}


def _card(case: str) -> dict:
    item = {"title": "Разместить сайт для студии", "project": "Vera", "state": "in_progress", "state_label": "в работе",
            "state_since": _at(minutes=-12), "age_s": 260000, "progress_text": LONG, "progress_age_s": 720,
            "next_step": "Подключить адрес", "asks_owner": False, "owner_signal": None, "attention_reason": None,
            "waiting_until": None, "wait_elapsed": False, "question_with": None, "next_checkpoint_at": None,
            "holder": {"agent": "claude", "session": "Site_Launch", "account": None, "lease_until": _at(hours=1)}}
    card = {"task_number": 64677, "performers": [*TEAM, "Site_Launch"], "responsible": "Site_Launch", "questions": [], "actions": ["pause", "cancel"],
            "work_seconds": 7920, "work_partial": True, "work_paused": 0, "tokens": 1250400, "tokens_partial": True,
            "holding": {"seconds": 21600, "marked": 7920, "waited": 9000, "unmarked": 4680, "at_least": True},
            "waiting_until": None, "waiting_reason": None, "estimate_hours": 3,
            "estimate": {"closed": False, "first_hours": 2, "remaining_seconds": 2880, "unmarked_seconds": 4680,
                         "ready_at": _at(hours=2), "waits": [], "history": []},
            "events": [_event(1, "created", "dot", "Разместить сайт"), _event(2, "claimed"), _event(9, "progress", text=LONG)]}
    if case == "owner":
        reason = "ответ Дмитрия: где разместить сайт"
        item |= {"state": "waiting", "asks_owner": True, "owner_signal": "question", "waiting_until": _at(hours=6, minutes=5), "attention_reason": reason,
                 "next_step": "Ответ Дмитрия: где разместить сайт."}
        card |= {"waiting_until": item["waiting_until"], "waiting_reason": reason}
    elif case == "dot":
        reason = "проверка DOT: точная версия и снимки"
        item |= {"state": "waiting", "waiting_until": _at(minutes=40), "attention_reason": reason}
        card |= {"waiting_until": item["waiting_until"], "waiting_reason": reason, "responsible": "DOT",
                 "holding": {"seconds": 23400, "marked": 7920, "waited": 15480, "unmarked": 0, "at_least": False},
                 "events": [*card["events"], _event(20, "qa_submitted")]}
    elif case == "problem":
        item |= {"state": "stale_progress", "state_label": "нет обновления 3 ч", "state_since": _at(hours=-3),
                 "attention_reason": "Исполнитель не ответил на два запроса", "next_checkpoint_at": _at(minutes=25)}
    elif case == "done":
        item |= {"state": "done", "state_label": "готово", "holder": None}
        card |= {"events": [*card["events"], _event(20, "qa_submitted"), _event(21, "qa_passed", "dot"), _event(30, "done")],
                 "actions": [], "estimate_hours": None, "estimate": {**card["estimate"], "closed": True, "remaining_seconds": None, "ready_at": None}}
    elif case == "new":
        item |= {"state": "unassigned", "state_label": "никто не взял", "state_since": _at(minutes=-2), "age_s": 120, "holder": None,
                 "progress_text": None, "progress_age_s": None, "next_step": None}
        card |= {"performers": [], "responsible": "Server_Dispatcher", "work_seconds": None, "work_partial": False, "holding": None,
                 "tokens": None, "tokens_partial": False, "estimate_hours": None, "events": card["events"][:1],
                 "estimate": {"closed": False, "first_hours": None, "remaining_seconds": None, "unmarked_seconds": 0,
                              "ready_at": None, "waits": [], "history": []}}
    return {"item": item, **card}


async def _open(chromium, served, width: int, state: dict):
    page, errors = await browser.open_console(chromium, served, width)

    async def detail(route):
        card = await (await route.fetch()).json()
        fake = _card(state["case"])
        await route.fulfill(json={**card, **fake, "item": {**card["item"], **fake["item"]}})

    await page.route(f"**/api/tasks/{KEY}", detail)
    await page.evaluate("location.hash = '#task:main:T-held'")
    card = page.locator("[data-card='task:main:T-held']")
    await card.locator(".task-summary").wait_for()
    return page, card, errors


STATES = {
    "owner": ("Ждёт", "ответ Дмитрия: где разместить сайт", "ещё 6 ч", "work", "accent"),
    "dot": ("Ждёт", "проверка DOT: точная версия и снимки", "ещё 39 мин", "check", "neutral"),
    "work": ("В работе", "последний отчёт 12 мин назад", "готовность", "work", "good"),
    "problem": ("Нет движения", "Исполнитель не ответил на два запроса", "уже 3 ч", "work", "serious"),
    "done": ("Готово", None, ":", "done", "good"),
    "new": ("Никто не взял", "диспетчер подбирает исполнителя", "уже 2 мин", "created", "warning"),
}


@pytest.mark.parametrize("width", [375, 1280])
@pytest.mark.parametrize("case", STATES)
async def test_state_line_and_path(served, chromium, case, width):
    word, text, side, now, tone = STATES[case]
    page, card, errors = await _open(chromium, served, width, {"case": case})
    try:
        state = card.locator(".task-state")
        await expect(state.locator(".status")).to_have_text(word)
        await expect(state.locator(".task-side")).to_contain_text(side)
        if text:
            await expect(state.locator(".task-text")).to_have_text(text)
        assert f"tone-{tone}" in await state.get_attribute("class")
        current = card.locator(".task-path [aria-current=step]")
        await expect(current).to_have_count(1)
        assert await current.get_attribute("data-key") == now
        if case == "owner":  # «Дальше» повторяло причину ожидания
            await expect(card.locator("[data-key=step-next]")).to_have_count(0)
        if case == "work":
            await expect(card.locator("[data-key=step-next]")).to_contain_text("Подключить адрес")
        if case == "done":  # одобрение без записи о выкладке не рисуется пройденным выпуском
            marks = await card.locator(".task-path li").evaluate_all("rows => rows.map(r => r.dataset.mark)")
            assert marks == ["past", "past", "past", "unknown", "now"]
        if case == "new":
            for part in ("time", "step-done", "step-next", "performers"):
                await expect(card.locator(f".task-summary [data-key={part}]")).to_have_count(0)
        assert await card.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, f"{case}-dark-{width}")
        if width == 1280 and case == "work":
            await page.evaluate("document.body.classList.remove('dark')")
            await browser.shot(page, f"{case}-light-{width}")
            await page.evaluate("document.body.classList.add('dark')")
            await page.get_by_role("button", name="Развернуть карточку").click()
            await browser.shot(page, f"{case}-expanded-{width}")
        assert errors == []
    finally:
        await page.context.close()


async def test_people_time_and_open_blocks_survive_live_update(served, chromium):
    state = {"case": "work"}
    page, card, errors = await _open(chromium, served, 1280, state)
    try:
        person = card.locator(".task-person")
        await expect(person).to_have_count(1)
        await expect(person).to_contain_text("держит и отвечает")
        bar = card.locator(".task-time [role=img]")
        label = (await bar.get_attribute("aria-label")).replace("\xa0", " ")
        assert label == ("Была у исполнителя не меньше 6 ч. Работа: не меньше 2 ч 12 мин, Ожидание: 2 ч 30 мин, "
                         "Не отмечено: не меньше 1 ч 18 мин")
        await expect(card.locator(".task-time")).to_contain_text("Токены ≥")

        folded = card.locator("[data-key=step-done]")
        await folded.locator("summary").focus()
        await page.keyboard.press("Enter")
        others = card.locator("[data-key=performers]")
        await others.locator("summary", has_text="ещё 8").click()
        await expect(others).to_contain_text("Codex_Asus")
        await card.locator("[data-key=more] summary").click()
        await expect(card.locator("[data-key=more]")).to_contain_text("Оценка работы агента")
        await browser.shot(page, "work-open-dark-1280")

        state["case"] = "dot"
        async with page.expect_response(f"**/api/tasks/{KEY}"):
            await tasks.update(room="main", task_id="T-held", agent="claude", fencing_token=1, next_action="Новый шаг")
        await expect(card.locator(".task-state .status")).to_have_text("Ждёт")
        await expect(card.locator(".task-bar i")).to_have_count(2)
        await expect(person).to_have_count(2)
        for key in ("step-done", "performers", "more"):
            assert await card.locator(f"[data-key={key}]").evaluate("e => e.open"), key
        assert errors == []
    finally:
        await page.context.close()


async def test_open_question_is_told_once(served, chromium):
    """Настоящая карточка с вопросом: строка говорит, чего ждём, сам вопрос стоит под ней один раз."""
    page, errors = await browser.open_console(chromium, served, 1280, "#task:main:T-held")
    try:
        card = page.locator("[data-card='task:main:T-held']")
        await expect(card.locator(".task-state .status")).to_have_text("Ждёт")
        await expect(card.locator(".task-state .task-text")).to_have_text("ответ Дмитрия")
        assert "tone-accent" in await card.locator(".task-state").get_attribute("class")
        await expect(card.locator(".page > .task-head + .asks .question")).to_have_text("Какой домен?")
        await expect(card.locator(".task-summary")).not_to_contain_text("Какой домен?")
        await browser.shot(page, "question-dark-1280")
        assert errors == []
    finally:
        await page.context.close()
