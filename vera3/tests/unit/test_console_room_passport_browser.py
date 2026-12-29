"""Exercise the Room passport with synthetic Hub references."""
import pytest
import test_console_browser as browser

served = browser.served
chromium = browser.chromium


@pytest.mark.asyncio
async def test_only_verified_room_client_opens_access_editor(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        result = await page.evaluate("""async () => {
          const {developerInfo} = await import('./static/js/views/agents-passport.js');
          const calls = [], ref = 'c'.repeat(64);
          function render(extra) {
            const node = developerInfo({reference:'sample', work:[], ...extra},
              Date.now(), (...args) => calls.push(args));
            const button = node.querySelector('[data-key^="verified-hub:"] button');
            if (button) button.click();
            return Boolean(button);
          }
          return {visible: [render({}), render({hub_client_id:7}),
            render({hub_client_id:7, hub_room_ref:'bad'}),
            render({hub_client_id:7, hub_room_ref:ref})], calls};
        }""")
        assert result["visible"] == [False, False, False, True]
        assert result["calls"] == [["agent-access", {"key": "room:7:" + "c" * 64}]]
        assert not errors
    finally:
        await page.context.close()
