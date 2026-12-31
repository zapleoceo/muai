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
BLOCK = """**BLOCKED** run 51636207235, PR #744 @ c11aaf7f882c
| шаг | итог |
|---|---|
| tools/list | 41 |
| repo_write | 403 scope_missing |
Повтор после выдачи `repo:write` на head_sha c11aaf7f882c."""
LONG = ("Собрана страница, проверены телефон и компьютер, исправлены отступы и подписи, загружены новые фотографии. "
        "Осталось подключить адрес и убедиться, что форма отправляет заявку на почту.")


def _at(**shift) -> str:
    return (utc_naive_now() + timedelta(**shift)).isoformat()


def _event(ident: int, kind: str, agent: str = "claude", text: str | None = None, session: str | None = None, **data) -> dict:
    return {"id": ident, "at": _at(minutes=ident - 60), "kind": kind, "agent": agent, "session": session, "text": text, "data": data or None}


def _worked(names: list[str]) -> list[dict]:
    """Кто держал карточку: каждый по часу, последний держит сейчас."""
    return [{"name": name, "agent": "codex" if name.startswith(("Codex", "Sol", "PM")) else "claude", "since": _at(hours=i - len(names)),
             "until": _at(hours=i - len(names) + 1)} for i, name in enumerate(names)]


def _card(case: str) -> dict:
    item = {"title": "Разместить сайт для студии", "project": "Vera", "state": "in_progress", "state_label": "в работе",
            "state_since": _at(minutes=-12), "age_s": 260000, "progress_text": LONG, "progress_age_s": 720,
            "next_step": "Подключить адрес", "asks_owner": False, "owner_signal": None, "attention_reason": None,
            "waiting_until": None, "wait_elapsed": False, "question_with": None, "next_checkpoint_at": None,
            "holder": {"agent": "claude", "session": "Site_Launch", "account": None, "lease_until": _at(hours=1),
                       "passport": {"name": "Claude, Acer: Запуск сайта", "model": "Claude Opus 5.6"}}}
    card = {"task_number": 64677, "performers": [*TEAM, "Site_Launch"], "performed": _worked([*TEAM, "Site_Launch"]), "responsible": "Site_Launch", "questions": [], "actions": ["pause", "cancel"],
            "work_seconds": 7920, "work_partial": True, "work_paused": 0, "tokens": 1250400, "tokens_partial": True,
            "holding": {"seconds": 21600, "marked": 7920, "waited": 9000, "unmarked": 4680, "at_least": True},
            "waiting_until": None, "waiting_reason": None, "estimate_hours": 3,
            "estimate": {"closed": False, "first_hours": 2, "remaining_seconds": 2880, "unmarked_seconds": 4680,
                         "ready_at": _at(hours=2), "waits": [], "history": []},
            "events": [_event(1, "created", "dot", "Разместить сайт"), _event(2, "claimed"), _event(9, "progress", text=LONG)]}
    if case.startswith("server"):
        served_by = ["broker-codex", "broker-claude"]
        card["performed"] = [{**span, "agent": span["name"]} for span in _worked(served_by)]
        if case == "server":
            item["holder"] = {"agent": "broker-claude", "session": None, "account": None, "lease_until": _at(hours=1), "passport": None}
            card["responsible"] = "broker-claude"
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
    elif case == "blocked":
        item |= {"title": "Подключить полный доступ к GitHub через Хаб", "state": "blocked", "state_label": "заблокирована",
                 "state_since": None, "holder": None, "attention_reason": BLOCK, "progress_text": "broker: изменений в репозитории нет",
                 "progress_age_s": 1200, "next_step": "Дмитрий разрешает Хабу запись в репозитории", "next_checkpoint_at": _at(hours=3)}
        card |= {"responsible": "DOT", "work_seconds": 35, "holding": {"seconds": 21600, "marked": 35, "waited": 9000, "unmarked": 12565, "at_least": True},
                 "estimate": {**card["estimate"], "waits": [{"kind": "waiting", "seconds": 9000}, {"kind": "blocked", "seconds": 7200}],
                              "history": [{"at": _at(hours=-2), "agent": "claude", "hours": 3, "previous": 2, "reason": "Нужна проверка прав"}]},
                 "events": [*card["events"][:2],
                            _event(9, "progress", text="Чтение репозиториев через Хаб работает. Запись пока закрыта."),
                            _event(20, "progress", "codex", "broker: прогон 51636207235 поставлен (agent:code)"),
                            _event(21, "blocked", text=BLOCK, session="Site_Launch"),
                            _event(40, "progress", "codex", "broker: изменений в репозитории нет")]}
    elif case == "done":
        item |= {"state": "done", "state_label": "готово", "holder": None}
        card |= {"events": [*card["events"], _event(20, "qa_submitted"), _event(21, "qa_passed", "dot"), _event(30, "done")],
                 "actions": [], "estimate_hours": None, "estimate": {**card["estimate"], "closed": True, "remaining_seconds": None, "ready_at": None}}
    elif case == "new":
        item |= {"state": "unassigned", "state_label": "никто не взял", "state_since": _at(minutes=-2), "age_s": 120, "holder": None,
                 "progress_text": None, "progress_age_s": None, "next_step": None}
        card |= {"performers": [], "performed": [], "responsible": "Server_Dispatcher", "work_seconds": None, "work_partial": False, "holding": None,
                 "tokens": None, "tokens_partial": False, "estimate_hours": None, "events": card["events"][:1],
                 "estimate": {"closed": False, "first_hours": None, "remaining_seconds": None, "unmarked_seconds": 0,
                              "ready_at": None, "waits": [], "history": []}}
    return {"item": item, **card}


async def _open(chromium, served, width: int, state: dict):
    page, errors = await browser.open_console(chromium, served, width)

    async def detail(route):
        card = await (await route.fetch()).json()
        fake = _card(state["case"])
        if "revisions" in state:
            fake["item"]["revisions"] = state["revisions"]
        await route.fulfill(json={**card, **fake, "item": {**card["item"], **fake["item"]}})

    await page.route(f"**/api/tasks/{KEY}", detail)
    await page.evaluate("location.hash = '#task:main:T-held'")
    card = page.locator("[data-card='task:main:T-held']")
    await card.locator(".task-summary").wait_for()
    return page, card, errors


async def _close_card(page):
    # Дочитать ответ route.fetch при фоновом обновлении до закрытия контекста.
    await page.unroute_all(behavior="wait")
    await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_revision_summary(served, chromium, width):
    revision = {"repo": "muai", "pr": 1033, "state": "merged", "release": "deployed", "sync": "fresh",
                "sha": "b" * 40, "ci": "success", "review": "pass", "qa": "qa_submitted", "checked": _at(minutes=-2)}
    page, card, errors = await _open(chromium, served, width, {"case": "work", "revisions": [revision]})
    try:
        links = card.locator(".task-links")
        await expect(links.locator("a").first).to_have_attribute("href", "https://github.com/zapleoceo/muai/pull/1033")
        await expect(links).to_contain_text("Выпущено")
        await expect(links).not_to_contain_text("bbbbbbb")  # версия и номера прогонов ниже
        facts = card.locator("[data-key=revisions]")
        await expect(facts).to_be_hidden()
        await card.locator("[data-key=details] > summary").click()
        await expect(facts).to_contain_text("Выпущено")
        await expect(facts.locator("a")).to_have_attribute("href", "https://github.com/zapleoceo/muai/pull/1033")
        await expect(facts).to_contain_text("Ревью PASS")
        assert await browser.no_sideways_scroll(page)
        assert errors == []
    finally:
        await _close_card(page)


STATES = {
    "owner": ("Ждёт", "ответ Дмитрия: где разместить сайт", "ещё 6 ч", "work", "accent"),
    "dot": ("Ждёт", "проверка DOT: точная версия и снимки", "ещё 39 мин", "check", "wait"),
    "work": ("В работе", "последний отчёт 12 мин назад", "готовность", "work", "good"),
    "problem": ("Нет движения", "Исполнитель не ответил на два запроса", "уже 3 ч", "work", "serious"),
    "blocked": ("Заблокирована", "Дальше: Дмитрий разрешает Хабу запись в репозитории", "уже 39 мин", "work", "critical"),
    "done": ("Готово", None, ":", "done", "good"),
    "new": ("Никто не взял", "требуется назначение PM", "уже 2 мин", "created", "warning"),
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
        await expect(current).to_be_hidden()
        if case == "done":  # одобрение без записи о выкладке не рисуется пройденным выпуском
            marks = await card.locator(".task-path li").evaluate_all("rows => rows.map(r => r.dataset.mark)")
            assert marks == ["past", "past", "past", "unknown", "now"]
        if case == "blocked":
            by = card.locator(".task-state .task-by")
            await expect(by).to_contain_text("Записал Claude, ")
            await expect(by).to_contain_text("следующая проверка ")
            await expect(card.locator("[data-key=step-done] .task-text")).to_have_text(
                "Чтение репозиториев через Хаб работает. Запись пока закрыта.")
            seen = await card.locator(".task-head, .task-summary").evaluate_all("nodes => nodes.map(n => n.innerText).join(' ')")
            for noise in ("broker", "51636207235", "c11aaf7", "|", "Первая оценка", "не отмечено", "Подтверждённая", "Токены"):
                assert noise not in seen, noise
            full = card.locator("[data-key=state] .task-full")
            await expect(full).to_be_hidden()
            assert await full.text_content() == BLOCK
        if case == "new":
            for part in ("time", "step-done", "step-next", "performers"):
                await expect(card.locator(f"[data-key={part}]")).to_have_count(0)
        assert await card.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, f"{case}-dark-{width}")
        if case in ("work", "blocked", "dot"):
            await page.evaluate("document.body.classList.remove('dark')")
            await browser.shot(page, f"{case}-light-{width}")
            await page.evaluate("document.body.classList.add('dark')")
        if width == 1280 and case == "work":
            await page.get_by_role("button", name="Развернуть карточку").click()
            await browser.shot(page, f"{case}-expanded-{width}")
        assert errors == []
    finally:
        await _close_card(page)


async def test_people_time_and_open_blocks_survive_live_update(served, chromium):
    state = {"case": "work"}
    page, card, errors = await _open(chromium, served, 1280, state)
    try:
        people = card.locator(".task-people")
        assert await people.locator("dt").all_inner_texts() == ["Исполнитель", "Взята", "Осталось"]
        await expect(people.locator(".executor-pill")).to_contain_text("Claude, Acer: Запуск сайта Claude Opus 5.6")
        details = card.locator("[data-key=details]")
        await details.locator("> summary").focus()
        await page.keyboard.press("Enter")
        assert await details.evaluate("e => e.open")
        formers = card.locator("[data-key=formers]")
        await expect(formers.locator(":scope > .task-person")).to_have_count(3)
        await expect(formers.locator("[data-key=Duet_Night]")).to_contain_text("–")
        label = (await card.locator(".task-time [role=img]").get_attribute("aria-label")).replace("\xa0", " ")
        assert label == "Время с карточкой: работа 2 ч 12 мин, ожидание 2 ч 30 мин, нет данных от 1 ч 18 мин"
        totals = (await card.locator(".task-totals").inner_text()).replace("\xa0", " ").split("\n")
        assert [t for t in totals if t.strip()] == ["Потрачено времени", "не меньше 2 ч 12 мин", "Токены", "≥ 1 250 400"]
        others = card.locator("[data-key=performers]")
        await others.locator("summary", has_text="ещё 5").click()
        await expect(others).to_contain_text("Codex")
        await browser.shot(page, "work-open-dark-1280")
        inner = card.locator("[data-key=service]")
        await inner.locator("summary", has_text="Служебное").click()
        await expect(inner).to_contain_text("Оценка работы агента")
        await expect(inner).to_contain_text("Site_Launch")

        state["case"] = "dot"
        async with page.expect_response(f"**/api/tasks/{KEY}"):
            await tasks.update(room="main", task_id="T-held", agent="claude", fencing_token=1, next_action="Новый шаг")
        await expect(card.locator(".task-state .status")).to_have_text("Ждёт")
        await expect(card.locator(".task-bar i")).to_have_count(2)
        await expect(inner).not_to_contain_text("Отвечает")  # второго имени нет и при чужом responsible
        for key in ("details", "performers", "service"):
            assert await card.locator(f"[data-key={key}]").evaluate("e => e.open"), key
        assert errors == []
    finally:
        await _close_card(page)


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


async def test_words_for_people(served, chromium):
    """Короткий текст берётся целиком, технический не показывается и не обрезается."""
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        found = await page.evaluate("""async texts => {
          const {gist, lead, lastDone} = await import('./static/js/views/task-words.js');
          return {gist: texts.map(gist), lead: texts.map(lead),
            none: lastDone([{kind:'progress', at:'2026-12-24T10:00:00', text:'broker: прогон 51 поставлен'},
              {kind:'progress', at:'2026-12-24T11:00:00', text:'Готовлю выпуск', data:{broker_run:{}}}])};
        }""", ["Ждём ключ от Дмитрия.", "Ждём выкладки (run 51636207235)", "**Нужен** доступ", BLOCK,
               "Проверка не прошла. Прогон 516 упал на 3f9c2ab71. Нужен повтор. Нужен доступ."])
        assert found == {
            "gist": ["Ждём ключ от Дмитрия.", "Ждём выкладки", "Нужен доступ", None, None],
            "lead": ["Ждём ключ от Дмитрия.", "Ждём выкладки", "Нужен доступ", None, "Проверка не прошла."], "none": None}
        assert errors == []
    finally:
        await page.context.close()


@pytest.mark.parametrize("holder", [None, "Site_Launch"])
async def test_server_agent_without_passport_has_a_name(served, chromium, holder):
    """Код broker-claude не виден ни у нынешнего исполнителя, ни среди прежних."""
    page, card, errors = await _open(chromium, served, 1280, {"case": "server" if holder is None else "server-before"})
    try:
        if holder is None:
            await expect(card.locator(".task-people .executor-pill")).to_have_text("Claude, сервер модель неизвестна")
        formers = card.locator("[data-key=formers]")
        await expect(formers.locator("[data-key=broker-codex] b")).to_have_text("Codex, сервер")
        for part in (formers, card.locator(".task-people")):
            await expect(part).not_to_contain_text("broker-")
        assert errors == []
    finally:
        await _close_card(page)


def _row(ident: str, state: str, label: str, responsible: str | None = None, holder: dict | None = None, **fields) -> dict:
    return {"room": "main", "task_id": ident, "title": ident, "project": "Vera", "area": "personal", "state": state,
            "state_label": label, "state_since": _at(minutes=-30), "age_s": 3600, "responsible": responsible, "holder": holder, **fields}


@pytest.mark.parametrize("width", [375, 1280])
async def test_board_names_the_executor_once(served, chromium, width):
    """На карточке доски одно имя: кто делает или за кем ход."""
    me = {"agent": "claude", "session": "Acer_Project_Cleanup", "account": None, "lease_until": _at(hours=1),
          "passport": {"name": "Claude, Acer: Порядок", "model": "Claude Opus 5.6"}}
    items = [
        _row("release", "in_progress", "в работе", "DOT", {"agent": "office-release", "session": None},
             progress_text="PR #1439 слит, жду выкладку"),
        _row("ci", "unassigned", "никто не взял", "PM", board_action={"role": "Ожидание", "actor": "PM",
             "condition": "Нужно подтверждение GitHub"}),
        _row("tiny", "waiting", "ждёт", "PM", board_stage="waiting", board_action={"role": "Подготовка", "actor": "pm",
             "condition": "PM ещё не записал рабочую оценку с обоснованием."}),
        _row("same", "in_progress", "в работе", "acer_project_cleanup", me),
        _row("two", "in_progress", "в работе", "DOT", me, assignee={"name": "Дот", "model": "GPT-6.1 Sol"}),
        _row("until", "waiting", "ждёт до срока", "Codex_Asus", waiting_until=_at(hours=4)),
        _row("free", "unassigned", "никто не взял", "Server_Dispatcher"),
        _row("stop", "blocked", "заблокирована", "owner"),
        _row("review", "blocked", "заблокирована", "Codex_Asus", board_stage="check"),
    ]
    page, errors = await browser.open_console(chromium, served, width)
    try:
        await page.route("**/api/queue/board", lambda route: route.fulfill(json={"items": items, "done_day": {"all": 0}, "completed_count": 0}))
        await page.evaluate("location.hash = '#tasks'")
        await page.reload()
        board = browser.view(page, "tasks").locator(".board")
        for ident, name in {
            "same": "Claude, Acer: Порядок", "two": "Claude, Acer: Порядок", "until": "Codex Asus",
            "free": "Без исполнителя", "stop": "Дима",
        }.items():
            await expect(board.locator(f"[data-task={ident}] .kwho .kname")).to_have_text(name)
        await expect(board.locator("[data-task=two] .kwho small")).to_have_text("Claude Opus 5.6")
        service = board.locator("[data-task=release]")
        await expect(service.locator(".kname")).to_have_text("Автовыкладка")
        await expect(service).to_contain_text("жду выкладку")
        await expect(service).not_to_contain_text("модель неизвестна")
        for ident, reason in (("ci", "подтверждение GitHub"), ("tiny", "рабочую оценку")):
            pending = board.locator(f"[data-task={ident}]")
            await expect(pending.locator(".kwho small")).to_have_text("Без исполнителя")
            await expect(pending.locator(".kname")).to_have_text("PM")
            await expect(pending).to_contain_text(reason)
        await expect(board).not_to_contain_text("Acer_Project_Cleanup")
        await expect(board.locator("[data-task=two]")).not_to_contain_text("Отвечает")
        await expect(board.locator("[data-task=two]")).not_to_contain_text("Дот")
        for theme in ("dark", "light"):
            await page.evaluate("dark => document.body.classList.toggle('dark', dark)", theme == "dark")
            await browser.shot(page, f"board-{theme}-{width}")
            await board.locator("[data-task=until]").scroll_into_view_if_needed()
            await browser.shot(page, f"board-wait-{theme}-{width}")
        assert await browser.no_sideways_scroll(page)
        assert errors == []
    finally:
        await page.context.close()
