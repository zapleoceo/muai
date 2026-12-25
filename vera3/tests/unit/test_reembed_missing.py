"""scripts/reembed_missing.py: пачки по id, курсор сохраняется, сбой брокера курсор не двигает."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "reembed_missing.py"


def _mod():
    spec = importlib.util.spec_from_file_location("reembed_missing", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_cursor_roundtrip_and_garbage(tmp_path: Path) -> None:
    mod = _mod()
    f = tmp_path / "cursor"
    assert mod.read_cursor(f) == 0
    mod.save_cursor(f, 4242)
    assert mod.read_cursor(f) == 4242
    f.write_text("oops", encoding="utf-8")
    assert mod.read_cursor(f) == 0
    assert mod.read_cursor(None) == 0


def test_stubs_are_not_embedded() -> None:
    mod = _mod()
    rows = [(1, "gmail", "Настоящее письмо про оплату"), (2, "gmail", "   ")]
    assert mod.select_embeddable(rows) == [(1, "Настоящее письмо про оплату")]


@pytest.mark.asyncio
async def test_walks_batches_and_saves_cursor(monkeypatch, tmp_path: Path) -> None:
    mod = _mod()
    pages = {0: [(1, "gmail", "a1"), (2, "gmail", "a2")], 2: [(5, "gmail", "a5")], 5: []}
    seen_after: list[int] = []

    async def fetch(after: int, n: int):
        seen_after.append(after)
        return pages[after]

    monkeypatch.setattr(mod, "fetch_pending", fetch)
    monkeypatch.setattr(mod, "_embed_batch", AsyncMock(side_effect=lambda t: [[0.1]] * len(t)))
    writer = AsyncMock(side_effect=lambda pairs: len(pairs))
    monkeypatch.setattr(mod, "write_embeddings", writer)
    cursor = tmp_path / "cursor"
    got = await mod.reembed(0, 2, 100, 0, cursor)
    assert got == {"seen": 3, "written": 3, "cursor": 5, "failed": 0}
    assert seen_after == [0, 2, 5]
    assert mod.read_cursor(cursor) == 5


@pytest.mark.asyncio
async def test_broker_failure_keeps_cursor(monkeypatch, tmp_path: Path) -> None:
    mod = _mod()
    monkeypatch.setattr(mod, "fetch_pending", AsyncMock(return_value=[(7, "gmail", "x")]))
    monkeypatch.setattr(mod, "_embed_batch", AsyncMock(return_value=[None]))
    writer = AsyncMock()
    monkeypatch.setattr(mod, "write_embeddings", writer)
    cursor = tmp_path / "cursor"
    mod.save_cursor(cursor, 6)
    got = await mod.reembed(6, 10, 100, 0, cursor)
    assert got["failed"] == 1 and got["cursor"] == 6
    assert mod.read_cursor(cursor) == 6
    writer.assert_not_called()
