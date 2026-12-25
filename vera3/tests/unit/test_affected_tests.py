"""scripts/affected_tests.py: какие тесты выбираются под изменение и что считается непроверенным."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "affected_tests.py"
sys.path.insert(0, str(SCRIPT.parent))

from affected_tests import needs_ci, ranked  # noqa: E402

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
