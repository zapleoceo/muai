"""Копия базы перед миграциями: без проверенной копии выкладка не запускает ни одной."""
from __future__ import annotations

import hashlib
import os
import shutil

import pytest
from deploy_stack_kit import Stack

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="нужен bash")
ADD = {"002_a": "SELECT 2;", "003_b": "SELECT 3;"}


@pytest.fixture
def stack(tmp_path):
    return Stack(tmp_path)


def _names(stack: Stack) -> list[str]:
    folder = stack.state / "copies"
    return sorted(path.name for path in folder.iterdir()) if folder.exists() else []


def _calls(stack: Stack, text: str) -> list[int]:
    return [i for i, call in enumerate(stack.get("calls")) if text in call]


def test_a_checked_copy_is_taken_once_before_the_first_migration(stack):
    copies = stack.state / "copies"
    copies.mkdir()
    old = [f"vera-pre-migration-2026010{day}-101010-7.dump" for day in range(1, 6)]
    for name in (*old, "foreign.dump"):
        (copies / name).write_bytes(b"x")
    done = stack.deploy(stack.commit("v2", ADD))
    assert done.returncode == 0, done.stdout + done.stderr
    [dump] = _calls(stack, "pg_dump")
    [checked] = _calls(stack, "pg_restore -f")
    assert _calls(stack, "compose build")[0] < dump < checked < _calls(stack, "INSERT INTO schema_migrations")[0]

    new = [name for name in _names(stack) if name not in old and name != "foreign.dump"]
    assert len(new) == 2   # копия и её контрольная сумма, временной папки нет
    copy, digest = (copies / name for name in new)
    assert digest.read_text(encoding="utf-8").split() == [hashlib.sha256(copy.read_bytes()).hexdigest(), copy.name]
    assert set(_names(stack)) >= {*old, "foreign.dump"}   # копии не удаляются никогда
    assert f"копия базы перед миграциями проверена: {copy.name}" in done.stdout
    assert "в копии НЕТ данных event_embeddings" in done.stdout
    assert "row-of-a-table" not in done.stdout + done.stderr
    assert "--exclude-table-data=event_embeddings" in stack.get("calls")[dump]
    if os.name != "nt":
        assert [path.stat().st_mode & 0o777 for path in (copies, copy, digest)] == [0o700, 0o600, 0o600]


def test_a_migration_of_the_embeddings_copies_them_too(stack):
    done = stack.deploy(stack.commit("v2", {"002_a": "ALTER TABLE Event_Embeddings ADD COLUMN note text;"}))
    assert done.returncode == 0, done.stdout + done.stderr
    [dump] = _calls(stack, "pg_dump")
    assert "exclude-table-data" not in stack.get("calls")[dump]
    assert "НЕТ данных" not in done.stdout


def test_no_copy_without_migrations(stack):
    done = stack.deploy(stack.commit("v2"))
    assert done.returncode == 0, done.stdout + done.stderr
    assert not _calls(stack, "pg_dump")
    assert not _calls(stack, "pg_table_size")
    assert _names(stack) == []


@pytest.mark.parametrize(("fault", "said"), [
    ("dump", "pg_dump завершился с ошибкой"),
    ("empty_dump", "файл копии пуст"),
    ("toc", "копия не читается"),
    ("cut_dump", "копия оборвана"),
    ("slow_dump", "срок копии 6с"),
    ("big_build", "мало места: свободно 3.00 ГБ, нужно 5.00 ГБ. Прошлые копии"),
])
def test_without_a_good_copy_no_migration_runs(stack, fault, said):
    stack.set(f"fail_{fault}", "")
    done = stack.deploy(stack.commit("v2", ADD), **({"PRE_MIGRATION_TIMEOUT_S": "6"} if fault == "slow_dump" else {}))
    assert done.returncode == 22, done.stdout + done.stderr
    assert said in done.stdout
    assert "ни одна миграция не запущена" in done.stdout
    assert "row-of-a-table" not in done.stdout + done.stderr
    assert stack.get("sql") == []
    assert stack.get("ledger") == ["001_base"]
    assert _names(stack) == []   # недописанное не выдаётся за копию
    assert not _calls(stack, "compose up")
    assert (stack.running(), stack.latest(), stack.tree()) == ({"img-v1"}, {"img-v1"}, "v1")
