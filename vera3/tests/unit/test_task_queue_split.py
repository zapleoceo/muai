"""Разделение room/task_queue: набор функций прежний, у каждой одно место, через старый модуль берут только его имена."""
from __future__ import annotations

import inspect
import re
from pathlib import Path

import pytest
from vera_shared.room import (
    queue_addressing,
    queue_checks,
    queue_filters,
    queue_list,
    queue_picker,
    task_queue,
)

VERA3 = Path(__file__).resolve().parents[2]
MODULES = (task_queue, queue_picker, queue_checks, queue_addressing, queue_filters, queue_list)

#: Все функции и классы прежнего task_queue и модуль, где каждое имя теперь определено.
HOME = {
    "next_task": task_queue, "_candidate_ids": task_queue,
    "picker": queue_picker, "Picker": queue_picker,
    "_still_eligible": queue_checks, "_deps_done": queue_checks,
    "_own_label": queue_addressing, "_named_for": queue_addressing,
    "_addressed_elsewhere": queue_addressing, "_delivery_reserved": queue_addressing,
    "_no_live_lease": queue_filters, "_not_waiting": queue_filters,
    "_unresolved_question": queue_filters, "_takeable": queue_filters,
    "list_tasks": queue_list, "held_by": queue_list,
}

#: Значения прежнего модуля.
VALUES = {"CANDIDATES": (task_queue, 50), "WHOLE_QUEUE": (queue_picker, 1000)}

#: Параметры и async функций, которые зовут снаружи; «*» — начало только именованных.
SIGNATURES = {
    "next_task": (True, ("*", "room", "agent", "project", "lease_seconds", "session", "account",
                         "skip_ref_prefix", "required_ref", "created_by", "skip_origin", "skip_office_intake",
                         "instance", "visit", "probe_only", "relay", "batch", "held_back")),
    "picker": (True, ("s", "*", "room", "agent", "first", "project", "session", "account", "lease_seconds",
                      "skip_ref_prefix", "required_ref", "created_by", "skip_origin", "skip_office_intake",
                      "visit", "probe_only", "relay", "batch", "via", "spoken", "joined")),
    "list_tasks": (True, ("*", "room", "status", "limit", "queue")),
    "held_by": (True, ("*", "room", "agent", "limit")),
    "_still_eligible": (True, ("s", "row", "now", "agent", "*", "broker_offer", "named")),
    "_deps_done": (True, ("s", "row")),
    "_delivery_reserved": (True, ("s", "row", "now", "identity")),
    "_no_live_lease": (False, ("now",)),
    "_not_waiting": (False, ("now",)),
    "_unresolved_question": (False, ()),
}

OWN = {"next_task", "_candidate_ids", "CANDIDATES"}
IMPORT = re.compile(r"vera_shared\.room\.task_queue import (\([^)]*\)|[^\n]*)")
ATTRIBUTE = re.compile(r"(?<!\w)task_queue\.(\w+)")
PATCHED = re.compile(r"setattr\(\s*task_queue\s*,\s*[\"'](\w+)")


def _params(fn) -> tuple[str, ...]:
    out: list[str] = []
    for p in inspect.signature(fn).parameters.values():
        if p.kind is p.KEYWORD_ONLY and "*" not in out:
            out.append("*")
        out.append(p.name)
    return tuple(out)


def _imported(names: str) -> list[str]:
    names = re.sub(r"#[^\n]*", "", names).strip().strip("()")
    return [part.split()[0] for part in names.split(",") if part.split()]


@pytest.mark.parametrize("name", sorted(HOME))
def test_each_name_lives_in_one_module(name):
    assert getattr(HOME[name], name).__module__ == HOME[name].__name__


def test_the_set_of_functions_is_the_same():
    defined = {name for module in MODULES for name, value in vars(module).items()
               if (inspect.isfunction(value) or inspect.isclass(value)) and value.__module__ == module.__name__}
    assert defined == set(HOME)
    for name, (is_async, params) in SIGNATURES.items():
        fn = getattr(HOME[name], name)
        assert (inspect.iscoroutinefunction(fn), _params(fn)) == (is_async, params), name
    assert inspect.isasyncgenfunction(task_queue._candidate_ids)
    assert [f for f in queue_picker.Picker.__dataclass_fields__] == [
        "query", "batches", "delivery", "quota", "ready", "take"]
    assert inspect.iscoroutinefunction(queue_picker.Picker.prepare)
    assert {name: getattr(module, name) for name, (module, _) in VALUES.items()} == {
        name: value for name, (_, value) in VALUES.items()}
    assert set(queue_list.Queue.__args__) == {"open", "unclaimed"}


def test_no_caller_takes_a_moved_name_through_task_queue():
    found = []
    for path in (p for top in ("services", "shared", "tests", "scripts") for p in (VERA3 / top).rglob("*.py")):
        text = path.read_text(encoding="utf-8", errors="replace")
        names = [n for m in IMPORT.finditer(text) for n in _imported(m.group(1))]
        names += ATTRIBUTE.findall(text) + PATCHED.findall(text)
        found += [f"{path.relative_to(VERA3)}: {name}" for name in names if name not in OWN]
    assert found == []


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__.rsplit(".", 1)[1])
def test_a_module_stays_small(module):
    assert len(Path(module.__file__).read_text(encoding="utf-8").splitlines()) <= 200
