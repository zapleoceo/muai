"""Возвраты разделены на модули: набор внешних имён прежний, у каждого одно место, переходников нет."""
from __future__ import annotations

import ast
import importlib
import inspect
import os
import subprocess
import sys
from pathlib import Path

import pytest

PACKAGE = "vera_shared.office.executors"
#: внешние имена broker_returns.py до разделения и модуль, где каждое теперь определено
BEFORE = {
    "RETURNED": "broker_return_record", "record_return": "broker_return_record",
    "REWORK_LIMIT": "broker_return_kinds", "WATCHDOG": "broker_return_kinds",
    "REWORK_NOTE": "broker_return_kinds", "UNCONFIRMED_LINE": "broker_return_kinds",
    "FROM_BASE": "broker_return_kinds", "Handed": "broker_return_kinds", "Rework": "broker_return_kinds",
    "SUBMITTED": "broker_return_state", "FAILED": "broker_return_state",
    "AUTHOR_FIRST": "broker_return_state", "OVER_LIMIT": "broker_return_state",
    "PickupReturns": "broker_return_state",
    "PAUSES": "broker_returns", "REMARKS_MAX": "broker_returns", "AUTHOR_HOLD": "broker_returns",
    "pickup_returns": "broker_returns",
    "RETURN_HINT": "broker_return_hint", "return_hint": "broker_return_hint",
    "without_brokers": "broker_return_offers",
}
#: прежние закрытые помощники разбора: их зовёт соседний модуль, поэтому имена без «_»
OPENED = {"other_agent", "rework_remarks", "checked_version", "same_version", "handed_of"}
#: внешние функции и их параметры до разделения
SIGNATURES = {
    "record_return": ["s", "room", "task_id", "principal", "fencing", "code"],
    "pickup_returns": ["s", "room", "task_id"],
    "return_hint": ["room", "task_id", "agent", "status"],
    "without_brokers": ["s", "task", "ranked"],
}
MODULES = sorted(set(BEFORE.values()))


def _module(name: str):
    return importlib.import_module(f"{PACKAGE}.{name}")


def _defined(name: str) -> set[str]:
    """Имена верхнего уровня без «_», которые модуль определяет сам, а не импортирует."""
    tree = ast.parse(Path(_module(name).__file__).read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return {one for one in names if not one.startswith("_") and one != "log"}


def test_the_public_names_are_the_same_and_each_has_one_home() -> None:
    found = {name: _defined(name) for name in MODULES}
    homes = [(one, module) for module, names in found.items() for one in names]
    assert len(homes) == len({one for one, _ in homes})  # ни одно имя не определено дважды
    assert {one for one, _ in homes} == set(BEFORE) | OPENED
    assert {one: module for one, module in homes if one in BEFORE} == BEFORE
    assert found["broker_return_kinds"] >= OPENED


@pytest.mark.parametrize("name", sorted(SIGNATURES))
def test_external_functions_keep_their_place_and_parameters(name: str) -> None:
    function = getattr(_module(BEFORE[name]), name)
    assert function.__module__ == f"{PACKAGE}.{BEFORE[name]}"
    assert list(inspect.signature(function).parameters) == SIGNATURES[name]
    assert inspect.iscoroutinefunction(function)


def test_broker_returns_keeps_no_adapters() -> None:
    """Старые имена других модулей из broker_returns больше не достать."""
    module = _module("broker_returns")
    used = {"Handed", "RETURNED", "PickupReturns"}  # их читает сам разбор журнала
    moved = {one for one, home in BEFORE.items() if home != "broker_returns"} - used
    assert moved and not {one for one in moved if hasattr(module, one)}


@pytest.mark.parametrize("name", MODULES)
def test_each_module_is_small_and_imports_alone(name: str) -> None:
    """Каждый модуль меньше 200 строк и импортируется первым: круговых импортов нет."""
    assert len(Path(_module(name).__file__).read_text(encoding="utf-8").splitlines()) <= 200
    env = os.environ | {"PYTHONPATH": os.pathsep.join(sys.path)}
    done = subprocess.run([sys.executable, "-c", f"import {PACKAGE}.{name}"], env=env,
                          capture_output=True, text=True, timeout=100, check=False)
    assert done.returncode == 0, done.stderr[-500:]
