"""Every file in vera3/docs is named in the index, and every index link points to a file."""
from __future__ import annotations

import re
from pathlib import Path

DOCS = Path(__file__).resolve().parents[2] / "docs"
INDEX = DOCS / "README.md"
LINK = re.compile(r"\]\((?:\./)?([^)#\s]+)(?:#[^)]*)?\)")
#: картинки — вложения документов, а не документы
ASSETS = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"}
HISTORY_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}-[a-z0-9-]+\.md$")


def _links() -> set[str]:
    return {m.group(1) for m in LINK.finditer(INDEX.read_text(encoding="utf-8"))
            if "://" not in m.group(1)}


def _documents() -> set[str]:
    return {path.relative_to(DOCS).as_posix() for path in DOCS.rglob("*")
            if path.is_file() and path != INDEX and path.suffix.lower() not in ASSETS}


def test_every_document_is_in_the_index():
    missing = sorted(_documents() - _links())
    assert not missing, f"add to vera3/docs/README.md: {missing}"


def test_every_index_link_exists():
    broken = sorted(name for name in _links() if not (DOCS / name).is_file())
    assert not broken, broken


def test_history_files_carry_a_date_in_the_name():
    names = [path.name for path in (DOCS / "history").glob("*") if path.is_file()]
    assert names
    assert all(HISTORY_NAME.match(name) for name in names), names
