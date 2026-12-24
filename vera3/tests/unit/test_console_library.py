"""Библиотека значков и портретов: доступ, имена, кэш, манифест и вид пульта без файлов."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from console_kit import client, console_app
from dashboard.console.pages import STATIC_DIR, shell_page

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
    # портрет после выхода не остаётся в кэше браузера
    assert found.headers["cache-control"] == ("no-store" if kind == "avatars" else "private, max-age=86400")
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


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["../../secret.webp", "inbox-64.webp", "../avatars/inbox-64.webp"])
async def test_a_link_is_not_followed(library, target, sqlite_db):
    try:
        (library / "graphite" / "link.webp").symlink_to(target)
    except OSError:
        pytest.skip("Windows без права на ссылки")
    async with client(console_app()) as c:
        assert (await c.get("/console/library/graphite/link.webp")).status_code == 404


@pytest.mark.asyncio
async def test_a_linked_kind_is_refused_and_a_linked_root_is_served(library, monkeypatch, sqlite_db):
    try:
        (library.parent / "root").symlink_to(library, target_is_directory=True)
        (library / "avatars").rename(library.parent / "outside")
        (library / "avatars").symlink_to(library.parent / "outside", target_is_directory=True)
    except OSError:
        pytest.skip("Windows без права на ссылки")
    monkeypatch.setenv("CONSOLE_LIBRARY_DIR", str(library.parent / "root"))
    async with client(console_app()) as c:
        assert (await c.get("/console/library/avatars/inbox-64.webp")).status_code == 404
        assert (await c.get("/console/library/graphite/inbox-64.webp")).status_code == 200


def test_page_asks_for_icons_only_when_they_exist(library, monkeypatch):
    assert "data-icons" in shell_page()
    monkeypatch.setenv("CONSOLE_LIBRARY_DIR", str(library / "absent"))
    assert "data-icons" not in shell_page()


def test_manifest_has_no_repeated_icons():
    text = (Path(STATIC_DIR) / "js" / "library.js").read_text(encoding="utf-8")
    names = re.findall(r': "([^"]+)"', text[text.index("ICONS"):text.index("const broken")])
    assert names and len(names) == len(set(names))
    assert all(re.fullmatch(r"[a-z0-9-]+", name) for name in names)


def test_pages_ask_for_pictures_by_a_relative_address():
    """На my.zapleo.com пульт открыт в корне сайта: адрес с `/console/` там отвечает 404."""
    scripts = {path.name: path.read_text(encoding="utf-8") for path in (STATIC_DIR / "js").rglob("*.js")}
    assert "`library/avatars/${portrait}-128.webp`" in scripts["portraits.js"]
    assert [name for name, text in scripts.items() if "/console/library" in re.sub(r"/\*.*?\*/", "", text, flags=re.S)] == []
