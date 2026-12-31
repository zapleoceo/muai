"""Фоновое обновление пульта меняет только данные: прокрутка, фильтры и набранное остаются."""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

import pytest
import test_console_browser as browser
from console_kit import console_token
from dashboard.console import session
from dashboard.console.pages import STATIC_VERSION

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio
# тот же экземпляр модуля, что у страницы: он помнит, какие поля трогал владелец
PRESERVE = f"import('./static/{STATIC_VERSION}/js/preserve.js')"

STREAM = """window.streams = [];
  window.EventSource = class extends EventTarget {
    constructor(url) { super(); this.url = url; streams.push(this); }
    emit(type, id) { this.dispatchEvent(new MessageEvent(type, {lastEventId: String(id)})); }
    close() { this.closed = true; }
  };
  window.emit = (type, id) => streams.at(-1).emit(type, id);
"""
AT = "2026-12-15T04:00:00"


async def new_page(chromium, served, width):
    context = await chromium.new_context(viewport={"width": width, "height": browser.WIDTHS[width]},
                                         reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    await context.add_init_script(STREAM)
    page = await context.new_page()
    page.set_default_timeout(10000)
    problems: list[str] = []
    page.on("pageerror", lambda error: problems.append(str(error)))
    return context, page, problems


@pytest.mark.parametrize("width", [375, 1280])
async def test_live_event_keeps_inbox_search_filter_and_scroll(served, chromium, width):
    context, page, problems = await new_page(chromium, served, width)
    title = "До события"
    preparation = "Исходное ТЗ"

    async def inbox(route):
        rows = [{"id": str(i), "source": "gmail", "at": AT, "title": title if i == 0 else f"Письмо {i}",
                 "text": "Текст", "decision": "action", "reason": "Ждут", "importance": 0, "project": "Vera",
                 "topics": [], "context": [], "memory": "", "task": None, "can_create": True} for i in range(40)]
        await route.fulfill(json={
            "sources": [{"id": "gmail", "title": "Почта", "connected": True, "last_at": AT, "count_24h": 3,
                         "detail": "Источник Почта", "link": None}],
            "next": None, "counts": {"pending": 0, "action": 40, "memory": 0, "noise": 0, "work": 0,
                                     "open": 0, "unclaimed": 0, "stuck": 0},
            "items": rows, "automation": {"enabled": True, "detail": "Приём включён"}})

    async def preparations(route):
        await route.fulfill(json={"items": [{"title": preparation, "status": "retry"}]})

    await context.route(re.compile(r"/console/api/inbox(\?|$)"), inbox)
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    await context.route("**/console/api/studio/pm-preparations", preparations)
    await page.goto(f"{served}/console/#inbox")
    inbox_view = browser.view(page, "inbox")
    await inbox_view.get_by_role("button", name="Лента", exact=True).click()
    await inbox_view.locator(".inbox-subject", has_text="До события").wait_for()
    await page.evaluate("emit('hello', 1)")
    search = inbox_view.get_by_role("searchbox")
    await search.fill("письмо")
    await inbox_view.locator('[data-filter="action"]').click()
    await inbox_view.locator('[data-filter="action"][aria-pressed=true]').wait_for()
    content = page.locator(".win[data-win='office'] .content")
    await content.evaluate("el => { el.scrollTop = 300; }")
    before = await content.evaluate("el => el.scrollTop")
    assert before > 0
    title = "После события"
    await search.evaluate("el => el.focus({preventScroll:true})")
    assert await content.evaluate("el => el.scrollTop") == before
    await page.evaluate("emit('change', 2)")
    await inbox_view.locator(".inbox-subject", has_text="После события").wait_for()
    assert await search.input_value() == "письмо"
    assert await search.evaluate("el => el === document.activeElement")
    assert await inbox_view.locator('[data-filter="action"]').get_attribute("aria-pressed") == "true"
    assert abs(await content.evaluate("el => el.scrollTop") - before) < 2

    select_text = """el => {
          document.activeElement.blur();
          const range = document.createRange();
          range.selectNodeContents(el);
          document.getSelection().removeAllRanges();
          document.getSelection().addRange(range);
        }"""
    await inbox_view.locator(".inbox-subject", has_text="После события").evaluate(select_text)
    refresh = f"async () => (await import('./static/{STATIC_VERSION}/js/store.js')).store.reread('inbox')"
    for next_title in ("Первое обновление", "Последнее обновление"):
        title = next_title
        assert await page.evaluate(refresh)
        assert await page.evaluate("document.getSelection().toString()") == "После события"
    await page.evaluate("document.getSelection().removeAllRanges()")
    await inbox_view.locator(".inbox-subject", has_text="Последнее обновление").wait_for()

    preparing = inbox_view.get_by_text("PM готовит ТЗ · Исходное ТЗ", exact=False)
    await preparing.evaluate(select_text)
    preparation = "Уточнённое ТЗ"
    async with page.expect_response(lambda response: response.url.endswith("/studio/pm-preparations")) as received:
        # Подготовку ТЗ экран читает не чаще раза в 15 секунд.
        await page.evaluate("() => { const now = Date.now; Date.now = () => now() + 16000; emit('change', 3); }")
    await (await received.value).finished()
    assert "Исходное ТЗ" in await page.evaluate("document.getSelection().toString()")
    await page.evaluate("document.getSelection().removeAllRanges()")
    await inbox_view.get_by_text("PM готовит ТЗ · Уточнённое ТЗ", exact=False).wait_for()
    assert not problems
    await context.close()


async def test_background_agents_refresh_keeps_filters_and_scroll(served, chromium):
    context, page, problems = await new_page(chromium, served, 1280)
    await page.clock.install()
    name = "Агент Атлас"

    async def api(route):
        path = urlsplit(route.request.url).path.split("/api/studio/", 1)[1]
        if path != "team":
            await browser.studio_api(route)
            return
        agents = [{**browser.ATLAS, "agent_def_id": f"agent-{i}", "name": f"Агент {i}"} for i in range(30)]
        agents[0]["name"] = name
        await route.fulfill(content_type="application/json", body=json.dumps({**browser.STUDIO["team"], "agents": agents}))

    await context.route(re.compile(r"/console/api/studio/"), api)
    await page.goto(f"{served}/console/#people")
    pane = browser.window(page, "team")
    await browser.open_directory(page, "агент")
    await pane.get_by_label("Команда или отдел").select_option("studio")
    await pane.locator(".ag-found").filter(has_text="Агент 29").first.wait_for()
    content = pane.locator(".ag-directory-results")
    await content.evaluate("el => { el.scrollTop = 400; }")
    before = await content.evaluate("el => el.scrollTop")
    assert before > 0
    await page.evaluate("document.activeElement.blur()")
    name = "Агент Атлас обновлён"
    await page.clock.run_for(62000)
    await pane.locator(".ag-found").filter(has_text="Агент Атлас обновлён").first.wait_for()
    assert await pane.get_by_role("searchbox", name="Поиск агентов").input_value() == "агент"
    assert await pane.get_by_label("Команда или отдел").input_value() == "studio"
    assert abs(await content.evaluate("el => el.scrollTop") - before) < 2
    assert not problems
    await context.close()


async def test_preserve_helper_restores_user_state_after_rerender(served, chromium):
    context, page, problems = await new_page(chromium, served, 1280)
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    await page.goto(f"{served}/console/#inbox")
    await page.evaluate("""() => {
      const root = document.createElement('div');
      root.id = 'probe';
      // CSP пульта запрещает style="…" в разметке: стили зонда задаются через adoptedStyleSheets.
      const sheet = new CSSStyleSheet();
      sheet.replaceSync(`#probe { position: fixed; top: 0; left: 0; z-index: 99999; background: #fff }
        #probe #list { height: 60px; overflow: auto } #probe #list div { height: 400px }`);
      document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
      root.innerHTML = `<div id=list><div>x</div></div>
        <textarea id=note></textarea><input id=free><details><summary>Ещё</summary>текст</details>
        <select id=pick><option value=a>A</option><option value=b>B</option></select>`;
      document.body.append(root);
      window.probe = root;
    }""")
    await page.locator("#probe #note").fill("черновик")
    await page.locator("#probe #free").fill("абвгд")
    await page.locator("#probe summary").click()
    await page.locator("#probe #pick").select_option("b")
    await page.evaluate("""() => {
      probe.querySelector('#list').scrollTop = 120;
      const free = probe.querySelector('#free');
      free.focus();
      free.setSelectionRange(1, 3);
      return new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)));  // событие scroll
    }""")
    result = await page.evaluate("""async () => {
      const { preserve } = await PRESERVE;
      const html = probe.innerHTML.replace(' open=""', '');
      // Два обновления в одном кадре: второе ещё не видело события прокрутки первого.
      preserve(probe, () => { probe.innerHTML = html; });
      preserve(probe, () => { probe.innerHTML = html; });
      const free = probe.querySelector('#free');
      return {
        scroll: probe.querySelector('#list').scrollTop,
        note: probe.querySelector('#note').value,
        free: free.value,
        focused: document.activeElement === free,
        range: [free.selectionStart, free.selectionEnd],
        open: probe.querySelector('details').open,
        pick: probe.querySelector('#pick').value,
      };
    }""".replace("PRESERVE", PRESERVE))
    assert result == {"scroll": 120, "note": "черновик", "free": "абвгд", "focused": True, "range": [1, 3],
                      "open": True, "pick": "b"}
    assert not problems
    await context.close()


RECORDS = """(html) => {
  document.getElementById('probe')?.remove();
  const root = document.createElement('div');
  root.id = 'probe';
  root.innerHTML = html;
  document.body.append(root);
}"""
RERENDER = """async (html) => {
  const { preserve } = await PRESERVE;
  preserve(probe, () => { probe.innerHTML = html; });
  return Object.fromEntries([...probe.querySelectorAll('input, select')].map(
    (el) => [el.closest('li')?.dataset.key ?? el.id ?? el.name, el.value]));
}""".replace("PRESERVE", PRESERVE)


def rows(keys, tag="li", attr=' data-key="{k}"'):
    return "<ul>" + "".join(f"<{tag}{attr.format(k=k)}><input aria-label=\"Заметка\"></{tag}>" for k in keys) + "</ul>"


async def probe_page(chromium, served):
    context, page, problems = await new_page(chromium, served, 1280)
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    await page.goto(f"{served}/console/#inbox")
    return context, page, problems


async def test_state_follows_record_id_and_never_moves_to_neighbour(served, chromium):
    context, page, problems = await probe_page(chromium, served)
    await page.evaluate(RECORDS, rows(["A", "B", "C"]))
    await page.locator("#probe li[data-key=B] input").fill("правка B")
    # Записи переставлены: правка остаётся у B.
    assert await page.evaluate(RERENDER, rows(["C", "B", "A"])) == {"C": "", "B": "правка B", "A": ""}
    # Редактируемая запись удалена: правка не переходит к соседней.
    assert await page.evaluate(RERENDER, rows(["A", "C"])) == {"A": "", "C": ""}
    assert not problems
    await context.close()


async def test_records_without_stable_key_get_no_state(served, chromium):
    context, page, problems = await probe_page(chromium, served)
    await page.evaluate(RECORDS, rows(["A", "B", "C"], attr=""))
    await page.locator("#probe li >> nth=1").locator("input").fill("правка")
    await page.locator("#probe li >> nth=1").locator("input").focus()
    result = await page.evaluate(RERENDER, rows(["C", "B"], attr=""))
    assert set(result.values()) == {""}
    assert await page.evaluate("document.activeElement === document.body")
    assert not problems
    await context.close()


async def test_select_and_untouched_fields_take_new_server_values(served, chromium):
    context, page, problems = await probe_page(chromium, served)
    select = '<select id="pick">{}</select>'
    option = '<option value="{0}">{0}</option>'
    await page.evaluate(RECORDS, select.format(option.format("a") + option.format("b"))
                        + '<input id="server" value="1"><input id="mine"><input id="pass" type="password">')
    await page.locator("#pick").select_option("b")
    await page.locator("#mine").fill("моё")
    await page.locator("#pass").fill("секрет")
    result = await page.evaluate(RERENDER, select.format(option.format("a") + option.format("c"))
                                 + '<input id="server" value="2"><input id="mine"><input id="pass" type="password">')
    # Выбранного варианта нет: остаётся значение нового дерева. Нетронутое поле получает данные сервера.
    assert result == {"pick": "a", "server": "2", "mine": "моё", "pass": ""}
    assert not problems
    await context.close()


async def test_finance_background_error_keeps_last_data(served, chromium):
    context, page, _problems = await new_page(chromium, served, 1280)
    await page.clock.install()
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    await page.goto(f"{served}/console/#finance")
    pane = browser.window(page, "finance").locator(".fin-page")
    await pane.get_by_role("button", name="Баланс", exact=True).wait_for()
    await page.evaluate("emit('hello', 1)")
    heading = pane.get_by_role("heading", name="Финансы")
    await heading.wait_for()

    async def fail(route):
        await route.fulfill(status=500, json={"detail": "Сбой фонового чтения"})

    await page.route(re.compile(r"/console/api/finance\?month="), fail)
    await page.clock.run_for(130000)
    await page.evaluate("emit('change', 2)")
    await page.clock.run_for(1000)
    await pane.locator(".fin-warning", has_text="Сбой фонового чтения").wait_for()
    await heading.wait_for()
    assert await pane.get_by_role("button", name="Баланс", exact=True).count()
    assert not await pane.get_by_text("Загружаем финансы…").count()
    await context.close()
