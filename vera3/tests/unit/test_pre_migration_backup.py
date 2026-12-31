"""Копия базы перед миграциями: без проверенной копии выкладка не запускает ни одной."""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess

import pytest
from deploy_stack_kit import VERA3, Stack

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
    foreign = {"foreign.dump", "vera-pre-migration-manual.dump", "finance-pre-review-20251224-2243.dump"}
    for name in (*old, *(f"{name}.sha256" for name in old), *foreign):
        (copies / name).write_bytes(b"x")
    done = stack.deploy(stack.commit("v2", ADD))
    assert done.returncode == 0, done.stdout + done.stderr
    [dump] = _calls(stack, "pg_dump")
    [checked] = _calls(stack, "pg_restore -f")
    assert _calls(stack, "pull ")[0] < dump < checked < _calls(stack, "INSERT INTO schema_migrations")[0]

    # Прежние и чужие копии целы. Новая опубликована одним каталогом только
    # после полного readback, проверки pg_restore и совпадения исходного SHA.
    kept = {*old, *(f"{name}.sha256" for name in old)}
    [new] = [name for name in _names(stack) if name not in kept | foreign]
    folder = copies / new
    [copy] = folder.glob("*.dump")
    digest = folder / f"{copy.name}.sha256"
    expected = hashlib.sha256(copy.read_bytes()).hexdigest()
    assert digest.read_text(encoding="utf-8").split() == [expected, copy.name]
    assert f"sha256={expected}" in (folder / "COMPLETE").read_text(encoding="utf-8")
    assert "verification=source_hash_nas_readback_pg_restore_full" in (folder / "COMPLETE").read_text()
    assert set(_names(stack)) == {*kept, *foreign, new}
    assert "старая копия базы удалена" not in done.stdout
    assert f"копия базы перед миграциями проверена: {copy.name}" in done.stdout
    assert "в копии НЕТ данных event_embeddings" in done.stdout
    assert "row-of-a-table" not in done.stdout + done.stderr
    assert "--exclude-table-data=event_embeddings" in stack.get("calls")[dump]
    if os.name != "nt":
        assert [path.stat().st_mode & 0o777 for path in (folder, copy, digest)] == [0o700, 0o600, 0o600]


def test_a_failed_migration_keeps_every_copy(stack):
    copies = stack.state / "copies"
    copies.mkdir()
    dumps = [f"vera-pre-migration-2026010{day}-101010-7.dump" for day in range(1, 4)]
    old = {*dumps, *(f"{name}.sha256" for name in dumps)}   # полные пары: уборка удалила бы лишние
    for name in old:
        (copies / name).write_bytes(b"x")
    done = stack.deploy(stack.commit("v2", {"002_a": "SELECT 2;", "003_bad": "SELECT BOOM;"}))
    assert done.returncode == 22, done.stdout + done.stderr
    assert set(_names(stack)) > old
    assert "копия базы удалена" not in done.stdout


def test_the_legacy_cleanup_is_not_called_on_a_direct_backup(stack):
    (stack.origin / "vera3/scripts/pre_migration_prune.sh").write_bytes(b"echo LEGACY_PRUNE_CALLED; exit 3\n")
    done = stack.deploy(stack.commit("v2", {"002_a": "SELECT 2;"}))
    assert done.returncode == 0, done.stdout + done.stderr
    assert "LEGACY_PRUNE_CALLED" not in done.stdout


def _prune(stack: Stack) -> subprocess.CompletedProcess[str]:
    return stack._bash('bash "$1"', (VERA3 / "scripts/pre_migration_prune.sh").as_posix())


@pytest.mark.parametrize("count", [0, 1, 2, 4])
def test_two_newest_copies_are_chosen_by_name(stack, count):
    copies = stack.state / "copies"
    copies.mkdir()
    # время файлов идёт наоборот: самая старая копия записана последней
    names = [f"vera-pre-migration-2026122{day}-010101-{99 - day}.dump" for day in range(count)]
    for age, name in enumerate(names):
        for path in (copies / name, copies / f"{name}.sha256"):
            path.write_bytes(b"x")
            os.utime(path, (1_800_000_000 - age * 86400,) * 2)
    folder = copies / "vera-pre-migration-20200101-010101-1.dump"
    folder.mkdir()
    done = _prune(stack)
    assert done.returncode == 0, done.stdout + done.stderr
    assert set(_names(stack)) == {folder.name, *names[-2:], *(f"{name}.sha256" for name in names[-2:])}


def test_a_dump_without_its_sum_takes_no_place_and_stays(stack):
    copies = stack.state / "copies"
    copies.mkdir()
    names = [f"vera-pre-migration-2026122{day}-010101-7.dump" for day in range(6)]
    unpaired = {names[0], names[4], names[5]}
    for name in names:
        (copies / name).write_bytes(b"x")
        if name not in unpaired:
            (copies / f"{name}.sha256").write_bytes(b"x")
    done = _prune(stack)
    assert done.returncode == 0, done.stdout + done.stderr
    assert set(_names(stack)) == {*unpaired, *names[2:4], *(f"{name}.sha256" for name in names[2:4])}


def test_no_folder_of_copies_is_not_an_error(stack):
    done = _prune(stack)
    assert (done.returncode, done.stdout) == (0, ""), done.stderr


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
    ("nas_guard", "NAS недоступен"),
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
    assert done.returncode == 24, done.stdout + done.stderr
    assert "база не готова к миграциям" in done.stdout
    assert said in done.stdout
    assert "ни одна миграция не запущена" in done.stdout
    assert "row-of-a-table" not in done.stdout + done.stderr
    assert stack.get("sql") == []
    assert stack.get("ledger") == ["001_base"]
    assert _names(stack) == []   # недописанное не выдаётся за копию
    assert not _calls(stack, "compose up")
    assert (stack.running(), stack.latest(), stack.tree()) == ({"img-v1"}, {"img-v1"}, "v1")


@pytest.mark.parametrize("enough_space", [True, False])
def test_previous_unfinished_and_ready_copies_are_never_removed(stack, enough_space):
    copies = stack.state / "copies"
    rest = copies / ".vera-pre-migration-Ab12Cd"
    rest.mkdir(parents=True)
    (rest / "vera.dump").write_bytes(b"cut")
    ready = {"vera-pre-migration-20260101-101010-7.dump": b"x", "vera-pre-migration-20260101-101010-7.dump.sha256": b"y"}
    for name, body in ready.items():
        (copies / name).write_bytes(body)
    state = stack.state.as_posix()
    available = f"cat '{state}/free'" if enough_space else "echo 1073741824"
    (stack.bin / "df").write_bytes(
        f"""#!/bin/bash
echo Avail
if [ "${{@: -1}}" != "{copies.as_posix()}" ]; then cat '{state}/free'
else {available}; fi
""".encode())
    done = stack.deploy(stack.commit("v2", ADD))
    assert done.returncode == (0 if enough_space else 24), done.stdout + done.stderr
    assert (rest / "vera.dump").read_bytes() == b"cut"
    assert {name: (copies / name).read_bytes() for name in ready} == ready
    if not enough_space:
        assert "база не готова к миграциям" in done.stdout
        assert stack.get("sql") == []
