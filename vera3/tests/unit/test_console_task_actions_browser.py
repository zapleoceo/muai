"""Действия владельца с задачей в Пульте: одно нажатие, причина по желанию, «Вернуть как было», сбой сервера."""
import json

import pytest
from test_console_browser import chromium, open_console, served  # noqa: F401
from vera_shared.room.owner_actions import pause_by_owner
from vera_shared.room.task_lifecycle import claim
from vera_shared.room.task_open import open_task
from vera_shared.room.task_wait import wait

DEFAULT = "решение владельца в Пульте"
FIRST = "cancel"  # «Отменить задачу» есть у любой незавершённой задачи
BLOCK = "[data-key='actions']"


async def open_card(chromium, served, task_id: str):  # noqa: F811
    page, problems = await open_console(chromium, served, 375, f"#task:main:{task_id}")
    card = page.locator(f"[data-card='task:main:{task_id}']")
    await card.locator(f"[data-action='{FIRST}']").first.wait_for()
    sent: list[tuple[str, dict]] = []

    def remember(request) -> None:
        if request.method == "POST" and "/actions/" in request.url:
            sent.append((request.url.rsplit("/", 1)[1], json.loads(request.post_data or "{}")))

    page.on("request", remember)
    return page, problems, card, sent


async def no_reason_form(card) -> None:
    assert not await card.get_by_role("button", name="Подтвердить").count()


@pytest.mark.asyncio
async def test_pause_in_one_click_with_undo(served, chromium):  # noqa: F811
    page, problems, card, sent = await open_card(chromium, served, "T-held")
    await card.locator("[data-action='pause']").click()
    await card.locator("[data-action='resume']").wait_for()
    await no_reason_form(card)
    await card.get_by_role("status").filter(has_text="Задача на паузе").wait_for()
    await card.locator(".story-text").filter(has_text=DEFAULT).first.wait_for()
    await card.get_by_role("button", name="Вернуть как было", exact=True).click()
    await card.locator("[data-action='pause']").wait_for()
    await card.get_by_role("status").filter(has_text="Действие отменено. Пауза снята").wait_for()
    assert not await card.get_by_role("button", name="Вернуть как было", exact=True).count()
    assert sent == [("pause", {"reason": ""}), ("resume", {"reason": ""})]
    assert not problems
    await page.context.close()


@pytest.mark.asyncio
async def test_resume_in_one_click_with_undo(served, chromium):  # noqa: F811
    await pause_by_owner(room="main", task_id="T-held", reason="заранее")
    page, problems, card, sent = await open_card(chromium, served, "T-held")
    await card.locator("[data-action='resume']").click()
    await card.locator("[data-action='pause']").wait_for()
    await no_reason_form(card)
    await card.get_by_role("status").filter(has_text="Пауза снята").wait_for()
    assert await card.get_by_role("button", name="Вернуть как было", exact=True).count() == 1
    assert sent == [("resume", {"reason": ""})]
    assert not problems
    await page.context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("action", "notice"), [
    ("continue", "Задача возвращена в очередь"), ("snooze", "Задача отложена")])
async def test_move_in_one_click_without_undo(served, chromium, action, notice):  # noqa: F811
    page, problems, card, sent = await open_card(chromium, served, "T-free")
    await card.locator(f"[data-action='{action}']").click()
    await card.get_by_role("status").filter(has_text=notice).wait_for()
    await no_reason_form(card)
    # обратного действия на сервере нет — кнопку «Вернуть как было» не обещаем
    assert not await card.get_by_role("button", name="Вернуть как было", exact=True).count()
    assert sent == [(action, {"reason": ""})]
    assert not problems
    await page.context.close()


@pytest.mark.asyncio
async def test_optional_reason_is_sent_when_typed(served, chromium):  # noqa: F811
    page, problems, card, sent = await open_card(chromium, served, "T-free")
    await card.get_by_label("Причина (необязательно)").fill(" дубль ")
    await card.locator("[data-action='snooze']").click()
    await card.get_by_role("status").filter(has_text="Задача отложена").wait_for()
    assert sent == [("snooze", {"reason": "дубль"})]
    assert await card.get_by_label("Причина (необязательно)").input_value() == ""
    assert not problems
    await page.context.close()


@pytest.mark.asyncio
async def test_wait_resolve_in_one_click(served, chromium):  # noqa: F811
    key = {"room": "main", "task_id": "T-wait"}
    await open_task(**key, title="Ждёт решения", project="Vera", agent="test", paths=None)
    lease = await claim(**key, agent="test", lease_seconds=600)
    await wait(**key, agent="test", fencing_token=lease["fencing_token"], until_seconds=3600,
               reason="Нужно решение", decision_owner="owner")
    page, problems, card, sent = await open_card(chromium, served, "T-wait")
    await card.locator("[data-action='wait_resolve']").click()
    await card.get_by_role("status").filter(has_text="Ожидание снято").wait_for()
    await card.locator("[data-action='wait_resolve']").wait_for(state="detached")
    await no_reason_form(card)
    assert sent == [("wait_resolve", {"reason": ""})]
    assert not problems
    await page.context.close()


@pytest.mark.asyncio
async def test_cancel_needs_one_confirmation_and_no_text(served, chromium):  # noqa: F811
    page, problems, card, sent = await open_card(chromium, served, "T-free")
    await card.locator("[data-action='cancel']").click()
    confirm = card.get_by_role("group", name="Подтверждение отмены")
    await confirm.wait_for()
    await confirm.get_by_role("button", name="Не отменять").click()
    await confirm.wait_for(state="hidden")
    assert sent == []
    await card.locator("[data-action='cancel']").click()
    await confirm.get_by_role("button", name="Да, отменить задачу").click()
    await card.locator(BLOCK).wait_for(state="detached")
    assert sent == [("cancel", {"reason": ""})]
    assert not problems
    await page.context.close()


@pytest.mark.asyncio
async def test_server_failure_shows_message_and_keeps_state(served, chromium):  # noqa: F811
    page, problems, card, sent = await open_card(chromium, served, "T-held")

    async def refuse(route) -> None:
        await route.fulfill(status=500, content_type="application/json",
                            body=json.dumps({"detail": "Сервер не ответил"}))

    await page.route("**/actions/pause", refuse)
    await card.get_by_label("Причина (необязательно)").fill("проверка")
    await card.locator("[data-action='pause']").click()
    await card.get_by_role("alert").filter(has_text="Сервер не ответил").wait_for()
    pause = card.locator("[data-action='pause']")
    assert await pause.is_enabled()
    assert not await card.locator("[data-action='resume']").count()
    assert not await card.get_by_role("status").filter(has_text="Задача на паузе").count()
    assert await card.get_by_label("Причина (необязательно)").input_value() == "проверка"
    stored = await page.request.get(served + "/console/api/tasks/main/T-held")
    assert "pause" in (await stored.json())["actions"]
    assert sent == [("pause", {"reason": "проверка"})]
    # отказ 500 здесь ожидаемый: браузер сам пишет его в консоль
    assert not [p for p in problems if "status of 500" not in p]
    await page.context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("gesture", ["hold-enter", "double-enter", "double-space"])
async def test_keyboard_cannot_cancel_by_accident(served, chromium, gesture):  # noqa: F811
    page, problems, card, sent = await open_card(chromium, served, "T-free")
    await card.locator("[data-action='cancel']").focus()
    if gesture == "hold-enter":
        for _ in range(5):  # повторный keydown без keyup — это автоповтор удержанной клавиши
            await page.keyboard.down("Enter")
        await page.keyboard.up("Enter")
    else:
        key = "Enter" if gesture == "double-enter" else "Space"
        await page.keyboard.press(key)
        await page.keyboard.press(key)
    await page.wait_for_timeout(500)
    assert sent == []
    assert await card.locator("[data-action='cancel']").is_enabled()
    assert not problems
    await page.context.close()
