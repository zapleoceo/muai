"""Версии библиотек закреплены: каждая зависимость, образы и CI берут один набор."""
from __future__ import annotations

import os
import re
import runpy
import shutil
import subprocess
from importlib.metadata import distributions
from pathlib import Path

import pytest
import tomllib

VERA = Path(__file__).resolve().parents[2]
PINS = VERA / "shared" / "constraints"
CI_PINS = VERA / "scripts" / "ci_constraints.txt"
CHECK = runpy.run_path(str(VERA / "scripts" / "ci_check_pins.py"))
read_pins, problems = CHECK["_pins"], CHECK["_problems"]
INSTAGRAPI_SERVICES = {"dashboard", "dispatcher"}
# Выключены, их удаляет PR #836.
UNPINNED_DOCKERFILES = {"ingestor-instagram", "ingestor-trello"}
BASH = shutil.which("bash")


def _requirements(pyproject: Path, *extras: str) -> set[str]:
    project = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]
    lines = list(project["dependencies"])
    for extra in extras:
        lines += project.get("optional-dependencies", {}).get(extra, [])
    names = {re.match(r"[\w.-]+", line)[0].lower().replace("_", "-") for line in lines}
    return names - {"vera-shared"}


@pytest.mark.parametrize(
    "pyproject", [VERA / "shared" / "pyproject.toml", *sorted(VERA.glob("services/*/pyproject.toml"))],
    ids=lambda path: path.parent.name,
)
def test_every_declared_dependency_is_pinned(pyproject: Path) -> None:
    pins = read_pins([PINS / "default.txt"])
    assert _requirements(pyproject) <= set(pins)
    assert _requirements(pyproject, "dev") <= set(pins | read_pins([CI_PINS]))


def test_sets_differ_only_in_pydantic() -> None:
    default, instagrapi = (read_pins([PINS / f"{name}.txt"]) for name in ("default", "instagrapi"))
    assert set(default) == set(instagrapi)
    assert {name for name in default if default[name] != instagrapi[name]} == {"pydantic", "pydantic-core"}


def test_python_images_install_with_their_pins() -> None:
    checked = 0
    for dockerfile in VERA.glob("services/*/Dockerfile"):
        service, text = dockerfile.parent.name, dockerfile.read_text(encoding="utf-8")
        installs = [line for line in text.splitlines() if line.startswith("RUN pip install")]
        if service in UNPINNED_DOCKERFILES or not installs:
            continue
        name = "instagrapi" if service in INSTAGRAPI_SERVICES else "default"
        assert all(f"-c /constraints/{name}.txt " in line for line in installs), service
        assert text.index("COPY shared/constraints/ /constraints/") < text.index("RUN pip install"), service
        checked += 1
    assert checked


def test_check_reports_missing_and_different_versions() -> None:
    pins = {"httpx": "0.29.0", "idna": "3.22"}
    assert problems({"httpx": "0.29.0", "pip": "26.0"}, pins) == []
    assert problems({"httpx": "0.28.0", "newlib": "1.0"}, pins) == [
        "httpx==0.28.0: pinned to 0.29.0", "newlib==1.0: no pinned version",
    ]


def test_own_package_seen_twice_is_not_a_library(tmp_path: Path) -> None:
    for folder, name in (("site/own-1.dist-info", "own"), ("src/own.egg-info", "own"), ("site/lib-2.dist-info", "lib")):
        info = tmp_path / folder
        info.mkdir(parents=True)
        for file in ("METADATA", "PKG-INFO"):
            (info / file).write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: 2\n", encoding="utf-8")
    (tmp_path / "site/own-1.dist-info/direct_url.json").write_text("{}", encoding="utf-8")
    found = distributions(path=[str(tmp_path / "site"), str(tmp_path / "src")])
    assert CHECK["_installed"](found) == {"lib": "2"}


@pytest.mark.skipif(BASH is None, reason="нужен bash")
@pytest.mark.parametrize(("mode", "pins"), [
    ("test", "shared/constraints/instagrapi.txt scripts/ci_constraints.txt"),
    ("typecheck", "shared/constraints/default.txt scripts/ci_constraints.txt"),
    ("report", "shared/constraints/default.txt scripts/ci_constraints.txt"),
])
def test_ci_installs_with_pins_and_fails_on_unpinned_package(tmp_path: Path, mode: str, pins: str) -> None:
    for name, body in {"pip": 'echo "pip $PIP_CONSTRAINT"', "python": 'echo "python $*"; exit 1'}.items():
        stub = tmp_path / name
        stub.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8", newline="\n")
        stub.chmod(0o755)
    result = subprocess.run(
        [BASH, "scripts/ci_install.sh", mode], cwd=VERA, capture_output=True, text=True, encoding="utf-8",
        env={**os.environ, "CI": "1", "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}, timeout=60,
    )
    lines = result.stdout.splitlines()
    assert f"python scripts/ci_check_pins.py {pins}" == lines[-1], result.stdout + result.stderr
    assert set(lines[:-1]) == {f"pip {pins}"}
    assert result.returncode != 0
