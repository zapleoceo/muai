"""U1: интерфейс пульта в одном месте — каталога `static/studio` нет, все ссылки файлов целы."""
import re

import pytest
from pathlib import Path

from dashboard.console.pages import STATIC_DIR

LINK = re.compile(r"""(?:from\s*|import\(\s*|import\s+|href=|src=|url\()["']?(\.{1,2}/[^"')\s]+|static/[^"')\s]+)""")


def test_studio_directory_is_gone_and_nothing_points_at_it():
    root = Path(STATIC_DIR)
    assert not (root / "studio").exists()
    for path in root.rglob("*"):
        if path.suffix in {".js", ".css", ".html"}:
            assert "static/studio" not in path.read_text(encoding="utf-8"), path


def test_every_relative_file_reference_resolves():
    root = Path(STATIC_DIR)
    missing = []
    for path in root.rglob("*"):
        if path.suffix not in {".js", ".css", ".html"}:
            continue
        for target in LINK.findall(path.read_text(encoding="utf-8")):
            base = root if target.startswith("static/") else path.parent
            clean = target.removeprefix("static/").split("?")[0]
            if clean.startswith("../login") or clean.endswith("/"):
                continue  # адреса страниц, а не файлов
            if not (base / clean).resolve().exists():
                missing.append(f"{path.relative_to(root)} -> {target}")
    assert missing == []


OLD_NAMES = ["ui.js", "context.js", "broker.js", "vera.js", "staff.js", "office.js", "desk.css", "apps.css",
             "workspace.css", "broker.css", "department.css", "center.css", "mark.svg", "dusk.webp"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", OLD_NAMES)
async def test_old_static_studio_address_still_serves_the_file(name):
    from console_kit import console_app
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(transport=ASGITransport(app=console_app()), base_url="http://t",
                           follow_redirects=False) as client:
        moved = await client.get(f"/console/static/studio/{name}")
        assert moved.status_code == 308
        final = await client.get(moved.headers["location"])
        assert final.status_code == 200 and final.content
        assert (await client.get("/console/static/studio/..%2Fx")).status_code in (308, 404)
