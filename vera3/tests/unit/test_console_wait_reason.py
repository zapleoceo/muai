"""Почему ждёт карточка доски: основание с сервера, короткий блок и полная причина (docs/office-wait-reason.md)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import test_console_browser as browser
from dashboard.console.pages import STATIC_VERSION
from dashboard.console.queue_view import board_view
from playwright.async_api import expect
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.owner_actions import pause_by_owner
from vera_shared.timeutil import utc_naive_now

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
LONG = ("Замер RAM на сервере: пик 7,1 ГБ при сборке, своп 1,2 ГБ, после перезапуска воркеров 5,4 ГБ. "
        "Подробности по каждому процессу ниже.\n"
        "Ждёт: замер Codex после сброса лимита 27.12\n"
        "Проверка: 27.12 после сброса\n" + "Строка отчёта. " * 40)
REPORT = "Замер RAM на сервере: пик 7,1 ГБ при сборке. " * 12
# Обычный отчёт со строками «Проверка:» и «Разблокирует:», но без «Ждёт:» — меток в нём нет.
STRAY = ("Сборка прошла, тесты зелёные.\nПроверка: pytest 412 passed\nРазблокирует: никто, всё готово\n"
         + "Строка отчёта. " * 20)
# «Ждёт:» есть, но «Проверка:» стоит далеко, в теле отчёта: это не метка ожидания.
FAR = "Ждёт: доступ к стенду\nРазблокирует: админ стенда\n\nОтчёт.\nПроверка: линтер чистый"


async def test_server_names_a_wait_without_basis(sqlite_db):
    now = utc_naive_now()
    until = now + timedelta(hours=2)
    async with sqlite_db() as db:
        for key, reason in (("missing", None), ("quota", "executor_quota"), ("stated", "Ждём окно релиза"),
                            ("mixed", "Сброс лимита подписки codex и ответ DOT по CI")):
            db.add(RoomTaskRow(room="main", task_id=key, title=key, created_by="codex", status="open",
                               waiting_until=until, waiting_reason=reason))
        db.add(RoomTaskRow(room="main", task_id="paused", title="paused", created_by="codex", status="in_progress",
                           lease_holder="claude", holder_session="s-1", lease_until=now + timedelta(minutes=15),
                           last_progress_at=now, waiting_until=until))
        db.add(RoomTaskRow(room="main", task_id="plain", title="plain", created_by="codex", status="open"))
    await pause_by_owner(room="main", task_id="paused", reason="Подожди меня")
    board = {item.task_id: item for item in (await board_view(utc_naive_now())).items}
    assert board["missing"].wait_basis == "missing"
    assert board["missing"].attention_reason == "Причина ожидания не указана"
    assert board["quota"].wait_basis == "quota"
    # Сложная причина с лимитом остаётся зависимостью: основание есть.
    assert board["stated"].wait_basis is None and board["mixed"].wait_basis is None
    assert board["paused"].wait_basis is None and board["plain"].wait_basis is None
    assert "wait_basis" not in board["stated"].model_dump()


async def test_written_reason_outlives_its_deadline(sqlite_db):
    now = utc_naive_now()
    past = now - timedelta(hours=1)
    async with sqlite_db() as db:
        for key, reason, live in (("held", "Ждём окно релиза", True), ("free", "Ждём окно релиза", False),
                                  ("quota", "executor_quota", True), ("empty", None, True)):
            db.add(RoomTaskRow(room="main", task_id=key, title=key, created_by="codex",
                               status="in_progress" if live else "open", waiting_until=past, waiting_reason=reason,
                               **({"lease_holder": "codex", "holder_session": "s-1", "last_progress_at": now,
                                   "lease_until": now + timedelta(minutes=15)} if live else {})))
        db.add(ConsoleStudioItemRow(kind="inbox_delivery", id="d-1", body={
            "room": "main", "task": "free", "state": "waiting_executor", "reason": "Нет свободного исполнителя",
            "at": now.isoformat()}))
    board = {item.task_id: item for item in (await board_view(now)).items}
    assert all(item.wait_elapsed and item.waiting_until == past for item in board.values())
    assert (board["held"].attention_reason, board["held"].wait_basis) == ("Ждём окно релиза", None)
    # Нынешняя помеха не теряется.
    assert board["free"].attention_reason == "Ждём окно релиза\nСейчас: Нет свободного исполнителя"
    assert (board["quota"].attention_reason, board["quota"].wait_basis) == ("executor_quota", "quota")
    assert (board["empty"].attention_reason, board["empty"].wait_basis) == (None, "missing")


async def test_facts_of_every_kind(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        found = await page.evaluate("""async ({long, report, stray, far}) => {
          const {waitFacts, shortReason} = await import('./static/js/views/wait-facts.js');
          const at = '2026-12-27T10:00:00';
          const base = {state: 'waiting', waiting_until: at, wait_elapsed: false};
          const of = (item) => waitFacts({...base, ...item});
          return {
            none: waitFacts({state: 'in_progress'}),
            answered: waitFacts({state: 'answered'}),
            owner: of({owner_signal: 'question', asks_owner: true, attention_reason: 'Какой домен?'}),
            pause: of({owner_signal: 'deferred', state: 'paused', waiting_until: null, attention_reason: 'Подожди меня'}),
            snooze: of({owner_signal: 'deferred', snoozed_until: at, waiting_until: null}),
            pm: of({question_with: 'PM'}),
            agent: of({waits_for: {kind: 'agent', agent: 'dot'}, attention_reason: 'Ждём ответ по ревью'}),
            task: of({waits_for: {kind: 'task', task_id: 'T-42'}}),
            hidden: of({waits_for: {kind: 'task'}}),
            decision: of({waits_for: {kind: 'owner'}, attention_reason: 'выбор тарифа'}),
            time: of({waits_for: {kind: 'time'}, attention_reason: 'Ждём окно релиза'}),
            missing: of({attention_reason: 'Причина ожидания не указана', wait_basis: 'missing'}),
            quota: of({attention_reason: 'executor_quota', wait_basis: 'quota'}),
            bare: of({}),
            marked: of({waits_for: {kind: 'time'}, attention_reason: long, next_checkpoint_at: '2026-12-26T09:00:00'}),
            report: of({waits_for: {kind: 'time'}, attention_reason: report}),
            elapsed: of({waits_for: {kind: 'time'}, attention_reason: 'Ждём окно', wait_elapsed: true}),
            // После срока сервер `waits_for` вида time уже не отдаёт.
            elapsedAlone: of({attention_reason: 'Ждём окно', wait_elapsed: true}),
            elapsedAgent: of({waits_for: {kind: 'agent', agent: 'dot'}, wait_basis: 'missing', wait_elapsed: true}),
            basisOwner: of({waits_for: {kind: 'owner'}, wait_basis: 'missing'}),
            mark: of({waits_for: {kind: 'task', task_id: 'T-42'}, attention_reason: 'depends_on=T-42'}),
            markLong: of({waits_for: {kind: 'task', task_id: 'T-42'}, attention_reason: 'depends_on=T-42\\n' + report}),
            markLost: of({waits_for: {kind: 'time'}, attention_reason: 'depends_on=T-9'}),
            badDate: of({waiting_until: 'скоро', attention_reason: 'Ждём окно'}),
            // Срок без текста, но сервер знает, кого ждут: известное сильнее пустого текста.
            basisAgent: of({waits_for: {kind: 'agent', agent: 'dot'}, wait_basis: 'missing',
                            attention_reason: 'Причина ожидания не указана'}),
            basisTask: of({waits_for: {kind: 'task', task_id: 'T-42'}, wait_basis: 'missing',
                           attention_reason: 'Причина ожидания не указана'}),
            basisQuota: of({waits_for: {kind: 'agent', agent: 'dot'}, wait_basis: 'quota',
                            attention_reason: 'executor_quota'}),
            basisQuotaTask: of({waits_for: {kind: 'task', task_id: 'T-42'}, wait_basis: 'quota',
                                attention_reason: 'executor_quota'}),
            basisTime: of({waits_for: {kind: 'time'}, wait_basis: 'missing',
                           attention_reason: 'Причина ожидания не указана'}),
            stray: of({waits_for: {kind: 'time'}, attention_reason: stray, next_checkpoint_at: null}),
            far: of({waits_for: {kind: 'time'}, attention_reason: far, waiting_until: null,
                     next_checkpoint_at: null}),
            shorts: [shortReason(null), shortReason('Ждём окно.'), shortReason('ждём: доступ к БД\\nдальше отчёт')],
          };
        }""", {"long": LONG, "report": REPORT, "stray": STRAY, "far": FAR})
        assert found["none"] is None and found["answered"] is None
        assert found["owner"]["kind"] == "owner" and found["owner"]["waits"] == "ответа Дмитрия: Какой домен?"
        assert found["owner"]["unblocks"] == "Ответ Дмитрия на вопрос в карточке"
        assert found["pause"]["kind"] == "pause" and found["pause"]["waits"] == "снятия паузы: Подожди меня"
        assert found["snooze"]["unblocks"].startswith("Срок ") and found["snooze"]["next"].startswith("До ")
        assert (found["pm"]["kind"], found["pm"]["waits"], found["pm"]["unblocks"]) == ("agent", "ответа PM", "Ответ PM")
        assert found["agent"]["waits"] == "Ждём ответ по ревью"
        assert found["agent"]["unblocks"].startswith("Ответ ") and "другого" not in found["agent"]["unblocks"]
        assert found["task"]["waits"] == "закрытия карточки T-42" and found["task"]["unblocks"] == "Закрытие карточки T-42"
        assert found["hidden"]["unblocks"] == "Закрытие связанной карточки"
        assert found["decision"]["kind"] == "decision" and found["decision"]["unblocks"] == "Решение Дмитрия"
        assert found["time"]["waits"] == "Ждём окно релиза" and found["time"]["full"] is None
        assert found["time"]["unblocks"] == "Событие не привязано: снимет срок или шаг исполнителя"
        assert found["time"]["next"].startswith("Срок ")
        assert found["task"]["kind"] == "task" and found["task"]["review"] is None
        for name in ("missing", "quota", "bare"):
            assert (found[name]["kind"], found[name]["waits"], found[name]["unblocks"]) == (
                "missing", "Причина не указана", "Неизвестно"), name
            assert found[name]["review"].startswith(("Нужен разбор", "Записан только лимит")), name
        assert "лимит исполнителя" in found["quota"]["review"] and found["quota"]["full"] == "executor_quota"
        assert found["missing"]["full"] is None
        marked = found["marked"]
        assert marked["waits"] == "замер Codex после сброса лимита 27.12" and marked["full"] == LONG
        assert marked["next"].startswith("27.12 после сброса · Следующая проверка ") and " · Срок " in marked["next"]
        # Длинный отчёт без строки «Ждёт:» не выдаётся за причину.
        assert found["report"]["waits"] == "Коротко не записано, полная причина ниже"
        assert found["report"]["full"] == REPORT
        assert found["elapsed"]["next"].startswith("Срок вышел ")
        alone = found["elapsedAlone"]
        assert (alone["kind"], alone["waits"], alone["review"]) == ("time", "Ждём окно", None)
        assert alone["next"].startswith("Срок вышел ") and "нужен шаг исполнителя" in alone["unblocks"]
        assert found["elapsedAgent"]["unblocks"].startswith("Ответ ")
        assert found["elapsedAgent"]["next"].startswith("Срок вышел ")
        assert (found["basisOwner"]["kind"], found["basisOwner"]["unblocks"]) == ("decision", "Решение Дмитрия")
        # Служебная метка не выдаётся за полную причину.
        assert found["mark"]["full"] is None and found["markLong"]["full"] == REPORT
        assert found["markLost"]["full"] is None and found["markLost"]["review"].endswith("depends_on=T-9")
        assert found["badDate"]["next"].startswith("Срок ")
        for name in ("basisAgent", "basisQuota"):
            facts = found[name]
            assert facts["kind"] == "agent" and facts["review"] is None, name
            assert facts["waits"].startswith("ответа ") and facts["unblocks"].startswith("Ответ "), name
            assert "Причина не указана" not in facts["waits"] and "executor_quota" not in facts["waits"], name
        for name in ("basisTask", "basisQuotaTask"):
            assert (found[name]["kind"], found[name]["waits"], found[name]["unblocks"], found[name]["review"]) == (
                "task", "закрытия карточки T-42", "Закрытие карточки T-42", None), name
        assert found["basisQuota"]["full"] == "executor_quota"  # полный текст всё равно в раскрытии
        # Срок без события и без текста — по-прежнему «Причина не указана».
        assert (found["basisTime"]["kind"], found["basisTime"]["unblocks"]) == ("missing", "Неизвестно")
        # «Проверка:» и «Разблокирует:» без «Ждёт:» — обычный отчёт, в блок не попадают.
        stray = found["stray"]
        assert stray["waits"] == "Сборка прошла, тесты зелёные." and stray["full"] == STRAY
        assert stray["unblocks"] == "Событие не привязано: снимет срок или шаг исполнителя"
        assert "pytest" not in stray["next"] and stray["next"].startswith("Срок ")
        # Метки берутся только подряд со строкой «Ждёт:», далёкая «Проверка:» из отчёта не берётся.
        far = found["far"]
        assert (far["waits"], far["unblocks"], far["next"]) == ("доступ к стенду", "админ стенда", None)
        assert found["shorts"] == [None, "Ждём окно.", "доступ к БД"]
        assert errors == []
    finally:
        await page.context.close()


def _item(key: str, **more) -> dict:
    until = (NOW + timedelta(hours=5)).replace(tzinfo=None).isoformat()
    return {"room": "main", "task_id": key, "title": f"Карточка {key}", "area": "work", "project": "Demo",
            "state": "waiting", "state_label": "ждёт до срока", "age_s": 60, "waiting_until": until,
            "wait_elapsed": False, **more}


@pytest.mark.parametrize("width", [375, 1280])
async def test_board_shows_why_each_card_waits(served, chromium, width):
    page, errors = await browser.open_console(chromium, served, width)
    items = [
        _item("w-long", attention_reason=LONG, waits_for={"kind": "time"}),
        _item("w-report", attention_reason=REPORT, waits_for={"kind": "time"}),
        _item("w-none", attention_reason="Причина ожидания не указана", wait_basis="missing"),
        _item("w-quota", attention_reason="executor_quota", wait_basis="quota"),
        _item("w-task", attention_reason="depends_on=T-42", waits_for={"kind": "task", "task_id": "T-42"}),
        _item("w-owner", state="needs_owner", asks_owner=True, owner_signal="question",
              attention_reason="Какой домен?", waits_for={"kind": "owner"}),
        _item("w-pause", state="paused", owner_signal="deferred", waiting_until=None,
              attention_reason="Подожди меня", waits_for={"kind": "owner"}),
    ]
    data = {"items": items}

    async def board(route):
        await route.fulfill(json={**data, "done_day": {"all": 0}, "completed_count": 0})

    async def reread(*changed: dict) -> None:
        data["items"] = [*changed, *[i for i in data["items"] if i["task_id"] not in {c["task_id"] for c in changed}]]
        await page.evaluate(
            f"async () => (await import('/console/static/{STATIC_VERSION}/js/store.js')).store.refresh('tasks')")

    try:
        await page.clock.install(time=NOW)
        await page.route("**/api/queue/board", board)
        await page.route("**/api/office-projects", lambda route: route.fulfill(json={"projects": []}))
        await page.goto(f"{served}/console/#tasks")
        await page.reload()
        root = browser.view(page, "tasks")

        def block(key: str):
            return root.locator(f"[data-task={key}] .kwait")

        long = block("w-long")
        await expect(long.locator("[data-wait-what]")).to_have_text("Ждёт: замер Codex после сброса лимита 27.12")
        await expect(long.locator("[data-wait-by]")).to_have_text(
            "Разблокирует: Событие не привязано: снимет срок или шаг исполнителя")
        await expect(long.locator("[data-wait-next]")).to_contain_text("27.12 после сброса")
        await expect(long.locator(".kwait-text")).to_be_hidden()
        await expect(block("w-report").locator("[data-wait-what]")).to_have_text(
            "Ждёт: Коротко не записано, полная причина ниже")
        for key in ("w-none", "w-quota"):
            await expect(block(key)).to_have_attribute("data-wait", "missing")
            await expect(block(key).locator("[data-wait-what]")).to_have_text("Ждёт: Причина не указана")
        await expect(block("w-quota").locator(".kwait-review")).to_contain_text("лимит исполнителя")
        await expect(block("w-task").locator("[data-wait-by]")).to_have_text("Разблокирует: Закрытие карточки T-42")
        await expect(block("w-owner")).to_have_attribute("data-wait", "owner")
        await expect(block("w-owner").locator("[data-wait-by]")).to_contain_text("Ответ Дмитрия")
        await expect(block("w-pause")).to_have_attribute("data-wait", "pause")
        await expect(block("w-pause").locator("[data-wait-what]")).to_have_text("Ждёт: снятия паузы: Подожди меня")

        # Полная причина раскрывается на месте и карточку не открывает; открытое раскрытие переживает обновление.
        await long.locator("summary").click()
        await expect(long.locator(".kwait-text")).to_be_visible()
        await expect(long.locator("summary")).to_have_attribute("aria-expanded", "true")
        assert page.url.endswith("#tasks")  # карточка задачи не открылась
        if width == 375:
            assert await long.locator("summary").evaluate("el => el.getBoundingClientRect().height") >= 40
        await expect(block("w-task").locator(".kwait-full")).to_have_count(0)
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, f"{width}-wait-reason")
        await long.locator("summary").click()
        await expect(long.locator(".kwait-text")).to_be_hidden()

        # Событие меняет основание: карточка с таймером получила зависимость, у пустой появилась причина.
        await reread(_item("w-report", attention_reason="depends_on=T-7", waits_for={"kind": "task", "task_id": "T-7"}),
                     _item("w-none", attention_reason="Ждём доступ к стенду", waits_for={"kind": "time"}))
        await expect(block("w-report").locator("[data-wait-by]")).to_have_text("Разблокирует: Закрытие карточки T-7")
        await expect(block("w-none")).to_have_attribute("data-wait", "time")
        await expect(block("w-none").locator("[data-wait-what]")).to_have_text("Ждёт: Ждём доступ к стенду")
        await expect(block("w-none").locator(".kwait-review")).to_have_count(0)
        assert errors == []
    finally:
        await page.context.close()
