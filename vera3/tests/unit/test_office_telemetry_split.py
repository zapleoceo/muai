"""Пульт, этап 8: чтение показателей Офиса разделено на модули; функции, пределы и места подмены прежние."""
from __future__ import annotations

import ast
import importlib
import inspect
import re
from pathlib import Path

VERA3 = Path(__file__).resolve().parents[2]
PACKAGE = "dashboard.console"
# Функции прежнего office_telemetry_repo.py: модуль → имя → параметры.
FUNCTIONS = {
    "office_telemetry_states": {
        "_clarifications": ["db", "room"],
        "_questions": ["db", "room", "active"],
        "_inbox_state": ["row", "questions"],
        "_paused": ["db", "room", "now", "active"],
        "_task_state": ["row", "now", "questions", "paused", "snoozed", "waiting"],
        "_task_origins": ["db", "room"],
    },
    "office_telemetry_current": {
        "_scope": ["room"],
        "_tasks": ["db", "room", "start"],
        "_current": ["db", "room", "now", "tasks"],
    },
    "office_telemetry_samples": {
        "_snapshot_id": ["room", "at"],
        "record_queue_sample": ["db", "room", "at"],
        "_history": ["db", "room", "start", "now"],
        "_period_metrics": ["history", "inbox", "task_flow", "start", "now", "limited"],
    },
    "office_telemetry_flow": {
        "_flow": ["db", "room", "start", "now", "tasks", "hours"],
    },
    "office_telemetry_leases": {
        "_leases": ["db", "room", "start", "now", "tasks"],
    },
    "office_telemetry_repo": {
        "office_telemetry_data": ["db", "room", "start", "now", "hours"],
    },
}
EXTERNAL = {"record_queue_sample", "office_telemetry_data"}
CONSTANTS = {
    ("office_telemetry_samples", "SNAPSHOT_KIND"): "office_telemetry_snapshot",
    ("office_telemetry_samples", "SAMPLE_SECONDS"): 300,
    ("office_telemetry_flow", "_MAX_FLOW"): 70_000,
    ("office_telemetry_leases", "_MAX_LEASE_EVENTS"): 25_000,
    ("office_telemetry_flow", "INBOX_SOURCE"): {
        "telegram": "telegram", "gmail": "email", "outlook": "email", "email": "email",
        "voice": "voice", "voice_help": "voice", "vera_listener": "voice", "listener": "voice",
        "slack": "slack", "office": "office", "chatgpt": "office"},
}
MOVED = {"SAMPLE_SECONDS", "SNAPSHOT_KIND", "INBOX_SOURCE", "record_queue_sample"}


def _module(name: str):
    return importlib.import_module(f"{PACKAGE}.{name}")


def _own(module) -> dict[str, list[str]]:
    return {name: list(inspect.signature(obj).parameters) for name, obj in vars(module).items()
            if inspect.isfunction(obj) and obj.__module__ == module.__name__}


def test_every_function_kept_its_parameters_and_lives_in_one_place():
    for name, expected in FUNCTIONS.items():
        assert _own(_module(name)) == expected, name
    names = [function for functions in FUNCTIONS.values() for function in functions]
    assert len(names) == len(set(names)) == 16


def test_the_set_of_external_functions_is_the_same():
    public = {function for functions in FUNCTIONS.values() for function in functions
              if not function.startswith("_")}
    assert public == EXTERNAL


def test_limits_and_constants_kept_their_values():
    for (module, name), value in CONSTANTS.items():
        assert getattr(_module(module), name) == value, name


def test_callers_and_patches_reach_the_real_module():
    from dashboard.console import office_telemetry

    samples = _module("office_telemetry_samples")
    assert office_telemetry.record_queue_sample is samples.record_queue_sample
    assert office_telemetry.SAMPLE_SECONDS is samples.SAMPLE_SECONDS
    assert office_telemetry.office_telemetry_data is _module("office_telemetry_repo").office_telemetry_data
    # no adapter: a moved name sits in the assembler only if its own code reads it
    # (SAMPLE_SECONDS goes into the answer as `sample_seconds`), and it is the real object
    repo = _module("office_telemetry_repo")
    tree = ast.parse(Path(inspect.getfile(repo)).read_text(encoding="utf8"))
    used = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
    kept = MOVED & set(vars(repo))
    assert kept <= used, kept - used
    assert all(getattr(repo, name) is getattr(samples, name) for name in kept), kept
    # `office_telemetry_repo.NAME` or `from …office_telemetry_repo import …NAME`, one line or in brackets
    old = re.compile(r"office_telemetry_repo(\.|\s+import\s+(\([^)]*|[^\n]*)\b)("
                     + "|".join(sorted(MOVED)) + r")\b")
    found = []
    for root in ("services", "shared", "scripts", "tests"):
        for path in (VERA3 / root).rglob("*.py"):
            if {"node_modules", ".venv", "site-packages"} & set(path.parts):
                continue
            if old.search(path.read_text(encoding="utf8", errors="ignore")):
                found.append(str(path.relative_to(VERA3)))
    assert found == []


def test_no_import_cycle_between_the_parts():
    graph = {}
    for name in FUNCTIONS:
        tree = ast.parse(Path(inspect.getfile(_module(name))).read_text(encoding="utf8"))
        graph[name] = {node.module.rsplit(".", 1)[-1] for node in ast.walk(tree)
                       if isinstance(node, ast.ImportFrom) and node.module
                       and node.module.rsplit(".", 1)[-1] in FUNCTIONS}
    done: set[str] = set()

    def visit(name: str, path: tuple[str, ...]) -> None:
        assert name not in path, path
        if name not in done:
            for child in graph[name]:
                visit(child, (*path, name))
            done.add(name)

    for name in graph:
        visit(name, ())


def test_each_module_is_short():
    for name in FUNCTIONS:
        path = Path(inspect.getfile(_module(name)))
        assert len(path.read_text(encoding="utf8").splitlines()) <= 200, path.name
