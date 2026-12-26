"""scripts/affected_tests.py: какие тесты выбираются под изменение и что считается непроверенным."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "affected_tests.py"
sys.path.insert(0, str(SCRIPT.parent))

from affected_tests import (  # noqa: E402
    GUARDS,
    TEST,
    links,
    needs_ci,
    ranked,
    ranked_deep,
)

UNIT = "vera3/tests/unit/"


def test_own_tests_go_first_then_the_most_related() -> None:
    tests = {
        f"{UNIT}test_new.py": "",
        f"{UNIT}test_both.py": "from vera_shared.office import (\n    queue,\n    waits,\n)\n",
        f"{UNIT}test_slow.py": "import vera_shared.office.waits\n",
        f"{UNIT}test_waits.py": "import vera_shared.office.waits\n",
        f"{UNIT}test_fast.py": 'monkeypatch.setattr("vera_shared.office.waits.now", 1)\n',
        f"{UNIT}test_same_word.py": "waits = 1\nfrom gateway import waits\n",
        f"{UNIT}test_script.py": 'SCRIPTS / "train.sh"\n',
    }
    changed = [f"{UNIT}test_new.py", "vera3/shared/vera_shared/office/waits.py",
               "vera3/shared/vera_shared/office/queue.py", "vera3/scripts/train.sh", "vera3/docs/office.md"]
    names = [p.removeprefix(UNIT) for p in ranked(changed, tests, {"tests/unit/test_slow.py": 9.0})]
    assert names == ["test_new.py", "test_waits.py", "test_both.py", "test_fast.py", "test_script.py",
                     "test_slow.py"]


def test_a_test_helper_leads_to_its_tests() -> None:
    tests = {f"{UNIT}test_a.py": "from room_kit import world\n", f"{UNIT}test_b.py": "import json\n"}
    assert ranked([f"{UNIT}room_kit.py"], tests, {}) == [f"{UNIT}test_a.py"]


def test_database_and_browser_files_are_left_to_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RUN_INTEGRATION_TESTS", raising=False)
    monkeypatch.delenv("CONSOLE_E2E", raising=False)
    assert needs_ci("vera3/tests/integration/test_x_pg.py", "")
    assert needs_ci(f"{UNIT}test_x.py", "from playwright.sync_api import expect")
    assert needs_ci(f"{UNIT}test_x_browser.py", "")
    assert not needs_ci(f"{UNIT}test_x.py", "")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


#: Чужие плагины из окружения (aiogram, hypothesis) удваивают запуск pytest, а проверяемый скрипт их не касается.
BARE = {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_PLUGINS": "pytest_asyncio.plugin"}


@pytest.mark.parametrize(("body", "limit", "code", "said"), [
    ("from pkg.mod import value\ndef test_v():\n    assert value == 2\n", 60, 0, "проверено 1"),
    ("from pkg.mod import value\ndef test_v():\n    assert value == 1\n", 60, 1, "УПАЛ: tests/unit/test_mod.py::test_v"),
    ("from pkg.mod import value\ndef test_v():\n    assert value == 3\n", 60, 0, "падало и до изменения"),
    ("import no_such_library\nfrom pkg.mod import value\n", 60, 3, "нет библиотеки no_such_library"),
    ("from pkg.mod import value\ndef test_v():\n    assert value == 1\n", -1, 3, "не хватило времени"),
], ids=["passes", "new_failure", "old_failure", "no_library", "no_time"])
def test_verdict(tmp_path: Path, body: str, limit: int, code: int, said: str) -> None:
    module = tmp_path / "vera3/shared/pkg/mod.py"
    test = tmp_path / "vera3/tests/unit/test_mod.py"
    for path in (module, test):
        path.parent.mkdir(parents=True)
    module.write_text("value = 1\n")
    (test.parent / "conftest.py").write_text(
        "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).parents[2] / 'shared'))\n")
    test.write_text(body)
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")
    module.write_text("value = 2\n")
    _git(tmp_path, "commit", "-qam", "change")
    done = subprocess.run([sys.executable, str(SCRIPT), base, "HEAD", "--limit", str(limit)], cwd=tmp_path,
                          env={**os.environ, **BARE, "PYTHONIOENCODING": "utf-8"},
                          capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert done.returncode == code, done.stdout + done.stderr
    assert said in done.stdout


@pytest.mark.parametrize(("changed", "broken"), [
    ("services/mcp/src/vera_mcp/auth.py", "test_read_contract_realms.py"),
    ("services/mcp/src/vera_mcp/room_enrollment.py", "test_office_canary_a_e2e.py"),
    ("services/mcp/src/vera_mcp/room_enrollment.py", "test_office_executor_client_contract.py"),
    ("shared/vera_shared/db/models_room.py", "test_room_source_kind.py"),
    ("services/dashboard/src/dashboard/console/financier/suggestions.py", "test_financier_pair_questions.py"),
    ("infra/migrations/999_new.sql", "test_migration_chain_pg.py"),
])
def test_deep_choice_finds_what_past_batches_broke(changed: str, broken: str) -> None:
    root = SCRIPT.parents[1]
    sources = {f"vera3/{p.relative_to(root).as_posix()}": p.read_text(encoding="utf-8")
               for folder in ("shared", "services", "scripts", "tests") for p in (root / folder).rglob("*.py")}
    tests = {p: text for p, text in sources.items() if TEST.match(p)}
    paths = [f"vera3/{changed}"]
    assert broken in {p.rsplit("/", 1)[-1] for p in ranked_deep(paths, tests, links(sources, paths), {})}


def test_guards_go_first_then_the_changed_tests_then_the_linked() -> None:
    unit = "vera3/tests/unit"
    guard, last_guard = GUARDS[0], GUARDS[1]
    tests = {f"{unit}/test_linked.py": "import pkg.low", f"{unit}/test_changed.py": "def test_a(): ...\n" * 50,
             f"{unit}/test_stranger.py": "", last_guard: "", guard: ""}
    paths = ["vera3/shared/pkg/low.py", f"{unit}/test_changed.py"]
    order = ranked_deep(paths, tests, links({**tests, paths[0]: ""}, paths), {})
    assert order == [guard, last_guard, f"{unit}/test_changed.py", f"{unit}/test_linked.py"]


def test_every_guard_exists() -> None:
    assert [p for p in GUARDS if not (SCRIPT.parents[2] / p).exists()] == []


def test_batch_check_goes_on_after_a_failure_and_names_the_pull_request(tmp_path: Path) -> None:
    shared, unit = tmp_path / "vera3/shared/pkg", tmp_path / "vera3/tests/unit"
    files = {
        shared / "low.py": "value = 1\n", shared / "other.py": "name = 1\n",
        shared / "mid.py": "from pkg.low import value\n",
        unit / "conftest.py":
            "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).parents[2] / 'shared'))\n",
        unit / "test_a_known.py": "import pkg.low\ndef test_k():\n    assert False\n",
        unit / "test_far.py": "from pkg.mid import value\ndef test_v():\n    assert value == 1\n",
        unit / "test_flags_registry.py": "def test_f():\n    pass\n",
        unit / "test_quiet.py": "import pkg.low\ndef test_q():\n    pass\n",
        unit / "test_together.py":
            "import sys\nimport pkg.mid\ndef test_t():\n    assert 'test_quiet' not in sys.modules\n",
    }
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", "-b", "master")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")
    for number, module, text in ((7, "low", "value = 2\n"), (8, "other", "name = 2\n")):
        _git(tmp_path, "switch", "-q", "-c", f"pr{number}", base)
        (shared / f"{module}.py").write_text(text)
        if number == 7:
            (unit / "test_quiet.py").write_text("import pkg.low\ndef test_q():\n    assert True\n")
        _git(tmp_path, "commit", "-qam", "change")
        _git(tmp_path, "switch", "-q", "master")
        _git(tmp_path, "merge", "-q", "--no-ff", "-m", f"Merge PR #{number}", f"pr{number}")
    done = subprocess.run([sys.executable, str(SCRIPT), base, "HEAD", "--deep", "--limit", "60"], cwd=tmp_path,
                          env={**os.environ, **BARE, "PYTHONIOENCODING": "utf-8"},
                          capture_output=True, text=True, encoding="utf-8", timeout=150)
    late = subprocess.run([sys.executable, str(SCRIPT), base, "HEAD", "--deep", "--limit", "-1"], cwd=tmp_path,
                          env={**os.environ, **BARE, "PYTHONIOENCODING": "utf-8"},
                          capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert late.returncode == 3, late.stdout + late.stderr
    assert "связанных файлов 5, проверено 0" in late.stdout and "общие сторожа — проверено 0 из 1" in late.stdout
    assert "изменённые тесты — проверено 0 из 1" in late.stdout and "не успело файлов 5." in late.stdout
    assert done.returncode == 1, done.stdout + done.stderr
    assert "изменённые тесты — проверено 1 из 1" in done.stdout
    assert "проверено 5" in done.stdout and "общие сторожа — проверено 1 из 1" in done.stdout
    assert "не успело файлов 0. Это не полный CI" in done.stdout
    assert "падало и до изменения: tests/unit/test_a_known.py::test_k" in done.stdout
    assert "УПАЛ: tests/unit/test_far.py::test_v — #7 (shared/pkg/low.py)\n" in done.stdout
    assert "упал один раз, отдельно проходит: tests/unit/test_together.py::test_t" in done.stdout
