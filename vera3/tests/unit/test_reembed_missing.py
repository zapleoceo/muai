"""scripts/reembed_missing.py: пачки по id, курсор сохраняется, мимо незаписанного он не проходит."""

from __future__ import annotations

import importlib.util
from pathlib import Path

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


class Store:
    """События, ждущие вектора, и записанное: вместо Postgres и брокера."""

    def __init__(self, mod, monkeypatch, ids: list[int]) -> None:
        self.ids, self.stored, self.calls = ids, set(), 0
        self.no_vector: set[str] = set()
        self.write_fails: dict[int, int] = {}
        monkeypatch.setattr(mod, "fetch_pending", self.fetch)
        monkeypatch.setattr(mod, "count_pending", self.count)
        monkeypatch.setattr(mod, "_embed_batch", self.embed)
        monkeypatch.setattr(mod, "write_embeddings", self.write)
        monkeypatch.setattr(mod, "stored_ids", self.which)
        monkeypatch.setattr(mod, "init_engine", self.nothing)

    async def nothing(self) -> None: ...

    async def fetch(self, after: int, n: int) -> list[tuple[int, str, str]]:
        return [(i, "gmail", f"письмо {i}") for i in self.ids
                if i > after and i not in self.stored][:n]

    async def count(self, after: int) -> int:
        return len(await self.fetch(after, 10**6))

    async def embed(self, texts: list[str]) -> list[list[float] | None]:
        self.calls += 1
        return [None if t in self.no_vector else [0.1] for t in texts]

    async def write(self, pairs: list[tuple[int, list[float]]]) -> int:
        for eid, _ in pairs:
            if self.write_fails.get(eid, 0) > 0:
                self.write_fails[eid] -= 1
            else:
                self.stored.add(eid)
        return len(pairs)

    async def which(self, ids: list[int]) -> set[int]:
        return self.stored & set(ids)


@pytest.mark.asyncio
async def test_walks_batches_and_saves_cursor(monkeypatch, tmp_path: Path) -> None:
    mod = _mod()
    store = Store(mod, monkeypatch, [1, 2, 5])
    cursor = tmp_path / "cursor"
    got = await mod.reembed(0, 2, 100, 0, cursor)
    assert got == {"seen": 3, "written": 3, "cursor": 5, "failed": 0}
    assert store.calls == 2 and mod.read_cursor(cursor) == 5


@pytest.mark.asyncio
async def test_cursor_stays_before_first_unwritten_event(monkeypatch, tmp_path: Path) -> None:
    mod = _mod()
    store = Store(mod, monkeypatch, [1, 2, 3, 4, 5])
    store.no_vector = {"письмо 2"}
    cursor = tmp_path / "cursor"
    got = await mod.reembed(0, 3, 100, 0, cursor)
    assert got == {"seen": 5, "written": 4, "cursor": 1, "failed": 1}
    assert mod.read_cursor(cursor) == 1
    assert store.calls == mod.ATTEMPTS + 1   # повтор ограничен, дальше пачка без сбоя
    store.no_vector = set()
    got = await mod.reembed(mod.read_cursor(cursor), 3, 100, 0, cursor)
    assert got == {"seen": 1, "written": 1, "cursor": 2, "failed": 0}
    assert store.stored == {1, 2, 3, 4, 5}


@pytest.mark.asyncio
async def test_failed_write_is_retried_without_second_payment(monkeypatch) -> None:
    mod = _mod()
    store = Store(mod, monkeypatch, [1, 2])
    store.write_fails = {2: 1}
    got = await mod.reembed(0, 10, 100, 0, None)
    assert got["failed"] == 0 and store.calls == 1
    store = Store(mod, monkeypatch, [1, 2])
    store.write_fails = {2: 99}
    got = await mod.reembed(0, 10, 100, 0, None)
    assert got["failed"] == 1 and got["cursor"] == 1 and store.calls == 1


@pytest.mark.asyncio
async def test_silent_broker_stops_the_run(monkeypatch, tmp_path: Path) -> None:
    mod = _mod()
    store = Store(mod, monkeypatch, list(range(7, 40)))
    store.no_vector = {f"письмо {i}" for i in range(7, 40)}
    cursor = tmp_path / "cursor"
    got = await mod.reembed(6, 10, 100, 0, cursor)
    assert got["failed"] == 10 and mod.read_cursor(cursor) == 6
    assert store.calls == mod.ATTEMPTS


def test_paid_calls_need_a_key_and_are_printed_first(monkeypatch, capsys, tmp_path: Path) -> None:
    mod = _mod()
    store = Store(mod, monkeypatch, list(range(1, 1001)))
    argv = ["x", "--pause", "0", "--cursor-file", str(tmp_path / "cursor")]
    monkeypatch.setattr("sys.argv", argv)
    assert mod.main() == 0
    out = capsys.readouterr().out
    assert "платных вызовов: 8, с повторами не больше 24" in out and "--pay" in out
    assert store.calls == 0
    monkeypatch.setattr("sys.argv", [*argv, "--pay"])
    assert mod.main() == 0
    assert store.calls == 8 and len(store.stored) == 500   # --limit по умолчанию
    store.no_vector = {"письмо 501"}
    assert mod.main() == 1


def test_zero_batch_is_rejected(monkeypatch) -> None:
    mod = _mod()
    monkeypatch.setattr("sys.argv", ["x", "--batch", "0"])
    with pytest.raises(SystemExit) as err:
        mod.main()
    assert err.value.code == 2
