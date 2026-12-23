"""Библиотека значков и портретов: доступ, имена, кэш, манифест и вид пульта без файлов."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import test_console_browser as shared
from console_kit import client, console_app
from dashboard.console.pages import STATIC_DIR, shell_page

served = shared.served
chromium = shared.chromium

# прозрачная точка 1x1 вместо настоящего рисунка: файлов набора в git нет
WEBP = bytes.fromhex("524946461a000000574542505650384c0d0000002f00000010071011118888fe0700")


@pytest.fixture
def library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "library"
    for kind in ("graphite", "aluminum", "avatars"):
        (root / kind).mkdir(parents=True)
        (root / kind / "inbox-64.webp").write_bytes(WEBP)
    (tmp_path / "secret.webp").write_bytes(b"secret")
    monkeypatch.setenv("CONSOLE_LIBRARY_DIR", str(root))
    return root


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["graphite", "aluminum", "avatars"])
async def test_file_is_served_to_the_signed_in_owner_only(library, kind, sqlite_db):
    url = f"/console/library/{kind}/inbox-64.webp"
    async with client(console_app()) as c:
        found = await c.get(url)
    assert found.status_code == 200 and found.content == WEBP
    assert found.headers["content-type"] == "image/webp"
    assert found.headers["cache-control"] == "private, max-age=86400"
    async with client(console_app(), signed_in=False) as c:
        refused = await c.get(url)
    assert refused.status_code == 401 and refused.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [
    "graphite/absent.webp", "wallpapers/inbox-64.webp", "graphite/Inbox-64.webp",
    "graphite/..%2F..%2Fsecret.webp", "graphite/%2E%2E%5C..%5Csecret.webp", "..%2F../secret.webp",
])
async def test_other_names_are_not_found(library, path, sqlite_db):
    async with client(console_app()) as c:
        answer = await c.get(f"/console/library/{path}")
    assert answer.status_code == 404
    assert "max-age" not in answer.headers.get("cache-control", "")


def test_page_asks_for_icons_only_when_they_exist(library, monkeypatch):
    assert "data-icons" in shell_page()
    monkeypatch.setenv("CONSOLE_LIBRARY_DIR", str(library / "absent"))
    assert "data-icons" not in shell_page()


def test_manifest_has_no_repeated_icons():
    text = (Path(STATIC_DIR) / "js" / "library.js").read_text(encoding="utf-8")
    names = re.findall(r': "([^"]+)"', text[text.index("ICONS"):text.index("const broken")])
    assert names and len(names) == len(set(names))
    assert all(re.fullmatch(r"[a-z0-9-]+", name) for name in names)


@pytest.mark.asyncio
async def test_every_section_has_an_icon_and_a_missing_file_falls_back(library, served, chromium):
    (library / "graphite" / "tasks-sm-24.webp").write_bytes(WEBP)
    page, _ = await shared.open_console(chromium, served, 1280, "#tasks")
    try:
        item = page.locator(".win.front aside .item")
        await item.first.wait_for()
        missing = await page.evaluate("""async () => {
          const {ICONS} = await import("/console/static/js/library.js");
          const {APPS} = await import("/console/static/js/apps.js");
          return Object.entries(APPS).flatMap(([id, app]) =>
            [`app:${id}`, ...app.sections.map(([key]) => key)]).filter(key => !(key in ICONS));
        }""")
        assert not missing
        # рисунок есть у одного раздела, остальные показывают нарисованный значок
        await page.locator('aside [data-section="tasks"] img').wait_for()
        await page.locator('aside [data-section="inbox"] svg').first.wait_for()
        assert await page.locator("aside [data-section='inbox'] img").count() == 0
    finally:
        await page.context.close()
