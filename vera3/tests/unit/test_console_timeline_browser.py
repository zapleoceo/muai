"""Timeline has no guessed durations, cross-session merges or manufactured task links."""
import pytest
import test_console_browser as browser
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium


@pytest.mark.asyncio
async def test_live_agent_timeline(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        await page.locator(".desk-agent-history summary").click()
        panel = page.get_by_role("region", name="Активность агентов")
        await expect(panel).to_be_visible()
        await page.evaluate("""async () => {
            const {timeline} = await import('./static/js/shell/timeline.js');
            const log = window.timelineActions = [];
            const view = timeline({openExecutor:r=>log.push(r.reference),task:(room,id)=>log.push([room,id]),
                open:(app,section,params)=>log.push([app,section,params.agent])});
            document.querySelector('.desk-timeline-panel').replaceWith(view);
            const live = {alive:true,presence:'working',status:'ready',reference:'a',label:'Вера · Разработка',
                last_seen_at:'2026-12-20T17:59:56',activity:[
                    {at:'2026-12-20T16:59:59Z',kind:'claimed',label:'Слишком рано'},
                    {at:'2026-12-20T17:00:00Z',kind:'claimed',label:'Задача принята'},
                    {at:'2026-12-20T17:30:00',kind:'blocked',label:'Проверка',title:'Рабочая задача'},
                    {at:'2026-12-20T17:30:00Z',kind:'progress',label:'Отчёт о работе'},
                    {at:'2026-12-20T17:55:00Z',kind:'done',label:'Задача выполнена',room:'main',
                        task_id:'fixture',title:'Настроить уведомления'},
                    {at:'2026-12-20T18:00:01Z',label:'Из будущего'}]};
            const person = {online:true,confirmed:true,registration_reference:'a',
                tasks:[{title:'Проверить сборку',room:'main',task_id:'build'}]};
            window.timelineData = {generated_at:'2026-12-20T18:00:00Z',registrations:[
                live,{...live,reference:'b',label:'Аналитик Студии',activity:[]},
                {...live,reference:'c',label:'Инженер ОТК',activity:live.activity.slice(1,3)},
                {...live,alive:false,presence:'offline',reference:'old',label:'Архив'},
                {...live,alive:false,presence:'offline',status:'disabled',reference:'off',label:'Отключён'}],
                executors:[person,{...person,registration_reference:'b',confirmed:false},
                    {...person,registration_reference:'c'},{...person,registration_reference:'c'}]};
            view.update(window.timelineData);
        }""")
        rows = panel.locator(".tl-row")
        await expect(rows).to_have_count(3)
        await expect(panel.locator(".tl-person").filter(has_text="Проверить сборку")).to_have_count(1)
        await expect(rows.first.locator(".tl-axis i")).to_have_count(5)
        await expect(rows.nth(1).locator(".tl-axis i")).to_have_count(1)
        assert await rows.first.locator('[data-tone="blocked"]').evaluate("el => el.style.left") == "50%"
        for width in (1280, 375):
            await page.set_viewport_size({"width": width, "height": 820})
            await panel.scroll_into_view_if_needed()
            assert await panel.evaluate("""el => [el, ...el.querySelectorAll('.tl-row,.tl-rows')].every(
                item => item.scrollWidth <= item.clientWidth + 1)""")
            await browser.shot(page, f"timeline-{width}")
        await rows.first.locator(".tl-person").click()
        await rows.first.locator(".tl-track").click()
        await panel.evaluate("el => el.update({...window.timelineData,generated_at:'2026-12-20T18:00:00.500Z'})")
        detail = panel.locator(".tl-detail")
        await expect(detail).to_be_visible()
        await expect(detail).not_to_contain_text("Слишком рано")
        await expect(detail).not_to_contain_text("Из будущего")
        await expect(detail.get_by_role("button").filter(has_text="Рабочая задача")).to_have_count(0)
        await detail.get_by_role("button").filter(has_text="Настроить уведомления").click()
        assert await page.evaluate("window.timelineActions") == ["a", ["main", "fixture"]]
        await panel.evaluate("""el => el.update({...window.timelineData, registrations:[], role_activity:[
            {role:'pm',label:'Менеджер проекта',activity:[{at:'2026-12-20T17:55:00Z',kind:'error',
                title:'Проверка ТЗ',label:'Ошибка запроса'}]},
            {role:'finance',label:'Финансист',activity:[{at:'2026-12-20T16:59:00Z',kind:'done'}]}]})""")
        await expect(rows).to_have_count(1)
        await expect(rows.first).to_contain_text("Брокер")
        await expect(rows.first.locator('[data-tone="pulse"]')).to_have_count(0)
        await expect(rows.first.locator('[data-tone="blocked"]')).to_have_count(1)
        await browser.shot(page, "timeline-role-375")
        await rows.first.locator(".tl-track").click()
        await expect(detail).to_contain_text("Проверка ТЗ")
        await expect(detail.get_by_role("button")).to_have_count(0)
        await rows.first.locator(".tl-person").click()
        assert await page.evaluate("window.timelineActions.at(-1)") == ["team", "agents-live", "pm"]
        await panel.evaluate("el => el.update({...window.timelineData, registrations:[]})")
        await expect(panel).to_contain_text("Нет подключений и событий за час")
        await panel.evaluate("el => el.update(null)")
        await expect(panel).to_contain_text("Сводка недоступна")
        assert not errors
    finally:
        await page.context.close()
