"""One directory for live actors, Office records and profiles, without matching by name."""
import pytest
import test_console_browser as browser

served = browser.served
chromium = browser.chromium
expect = browser.playwright.expect


@pytest.mark.asyncio
async def test_directory_identity_and_cross_source_filters(served, chromium):
    page, problems = await browser.open_console(chromium, served, 1280)
    try:
        await page.evaluate("""async () => {
          const {agentDirectory} = await import("./static/js/views/agent-directory.js");
          const {participants} = await import("./static/js/views/agents-participants.js");
          const {roster} = await import("./static/js/views/agents-screen-data.js");
          const {patchChildren} = await import("./static/js/patch.js");
          const at = "2026-12-20T12:00:00", label = "Лира";
          const member = {reference:"live", label, model:"GPT-6", machine:"Acer",
            alive:true, status:"ready", presence:"free"};
          const office = {agent:"dot", session:"Сессия", confirmed:true, online:true,
            registration_reference:"live", last_seen_at:at, assigned:[{title:"Сводка продаж"}]};
          const data = {dispatcher:{}, officeAt:at, generated_at:at,
            roles:[{id:"developer", name:"Разработчики", tools:[{id:"dev", name:"Программирование"}]}],
            managed:[{id:"other", project:"acme", name:"Сервис"}, {id:"dev", project:"vera", name:"Скрытый"}],
            profiles:[{agent_def_id:"star", name:label, active:true, policy:{department:"Студия"}}],
            local:[{agent_def_id:"budget", name:"Бюджет", local:true, active:true}],
            accounts:[{label:"team@example.test", provider:"openai", key:"private-key", sessions:[member]}],
            people:[office], registrations:[{reference:"old", last_seen_at:at, principal:"dot", label,
              presence:"offline", status:"offline"}]};
          const root = document.createElement("div");
          root.id = "directory-test";
          root.style.cssText = "position:fixed;inset:0 auto 0 0;width:320px;z-index:9999;background:var(--bg)";
          document.body.append(root);
          const directory = agentDirectory(item => { root.dataset.picked = item.profile?.name || item.id; });
          function draw() {
            const {actors} = participants(data, roster(data));
            directory.update(data, actors);
            patchChildren(root, [directory.view()]);
          }
          draw();
          root.rename = () => { data.profiles[0] = {...data.profiles[0], name:"Новое имя"}; draw(); };
        }""")
        directory = page.locator("#directory-test")
        rows = directory.locator(".ag-found")
        search = directory.get_by_role("searchbox")
        scope = directory.get_by_label("Команда или отдел")
        await expect(rows.filter(has_text="Лира")).to_have_count(3)
        await expect(rows.locator(".portrait[data-portrait=stik]")).to_have_count(2)
        await expect(directory.locator("[data-role=developer]")).to_have_count(1)
        await expect(directory.locator("[data-role=developer] .portrait")).to_have_attribute("data-portrait", "automation")
        await expect(directory.locator("[data-kind=dispatcher] .portrait")).to_have_attribute("data-portrait", "mail_sorter")
        assert "private-key" not in await directory.inner_html()
        assert "Скрытый" not in await directory.inner_text()
        await search.fill("Сводка продаж")
        await expect(rows).to_have_count(1)
        await expect(rows).to_have_attribute("data-kind", "actor")
        await scope.select_option("office")
        await expect(rows).to_have_count(1)
        await search.fill("")
        for group, name in (("registry", "Лира"), ("server", "Сервис"), ("local", "Бюджет"),
                            ("dept:Студия", "Лира")):
            await scope.select_option(group)
            await expect(rows.filter(has_text=name)).to_have_count(1)
        profile = await rows.element_handle()
        await directory.evaluate("root => root.rename()")
        await expect(rows).to_have_text("Новое имяВключён")
        assert await profile.evaluate("button => button.isConnected")
        await rows.click()
        await expect(directory).to_have_attribute("data-picked", "Новое имя")
        assert not problems
    finally:
        await page.context.close()
