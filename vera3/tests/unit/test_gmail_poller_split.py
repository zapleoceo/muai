"""Пульт, этап 8: poller.py разделён по обязанностям. Набор внешних функций, классов, методов и их
параметры прежний, каждое имя определено в одном модуле, модули не длиннее 200 строк, круговых
импортов нет, подмены в тестах попадают туда, где имя читают, и все модули едут в образ службы."""
from __future__ import annotations

import ast
import importlib
import inspect
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.join(
    os.path.dirname(__file__), "..", "..",
    "services", "ingestor-gmail", "src"))

os.environ.setdefault("GMAIL_CLIENT_ID", "test-cid")
os.environ.setdefault("GMAIL_CLIENT_SECRET", "test-csec")

VERA3 = Path(__file__).resolve().parents[2]
SERVICE = VERA3 / "services" / "ingestor-gmail"
PACKAGE = "ingestor_gmail"
MODULES = ("gmail_cursor", "mailbox", "mailbox_sync", "mailbox_poll", "poller")

#: функции и классы уровня файла прежнего poller.py: модуль → имя → параметры (у класса — полей)
BEFORE = {
    "gmail_cursor": {
        "filter_new_ids": ["all_ids", "per_run", "account"],
        "build_query": ["last_polled_at"],
    },
    "mailbox": {
        "Mailbox": ["credential", "access", "expires", "failures", "retry_at", "reconcile_at", "task",
                    "letters", "cursor"],
        "_access_token": ["acc", "box"],
    },
    "mailbox_sync": {
        "Sync": ["account", "token", "inserted", "processed", "next_full", "letters", "fetched",
                 "postponed", "seen", "broken"],
    },
    "mailbox_poll": {
        "_retry_delay": ["error", "failures"],
        "poll_account": ["acc", "box"],
    },
    "poller": {
        "schedule": ["boxes"],
        "start_hub_server": [],
        "main_loop": [],
    },
}
SYNC_METHODS = {"save_page": ["self", "ids"], "save_letter": ["self", "mid"], "write": ["self", "specs"],
                "set_aside": ["self", "mid", "error"], "add_attachments": ["self", "msg", "spec"],
                "run": ["self", "box"], "held": ["self"], "after_listing": ["self", "box", "pause"],
                "reconcile": ["self"]}
#: постоянные прежнего poller.py — в модуле, который их читает
CONSTANTS = {"gmail_cursor": {"CURSOR_OVERLAP"}, "mailbox_sync": {"MAX_PER_RUN"},
             "mailbox_poll": {"POLL_S", "_NO_SCOPE_ERROR"}}
#: что подменяют тесты Gmail: модуль → имена, которые там же и читаются
PATCHED = {
    "mailbox": {"decrypt", "refresh_access", "monotonic"},
    "mailbox_sync": {"insert_events", "_format_event", "fetch_full_messages", "attachment_blocks",
                     "MAX_PER_RUN", "monotonic"},
    "mailbox_poll": {"monotonic"},
    "poller": {"poll_account"},
}


def _module(name: str):
    return importlib.import_module(f"{PACKAGE}.{name}")


def _tree(name: str) -> ast.Module:
    return ast.parse(Path(inspect.getfile(_module(name))).read_text(encoding="utf-8"))


def _defined(module) -> dict[str, list[str]]:
    found = {}
    for key, value in vars(module).items():
        if inspect.isfunction(value) and value.__module__ == module.__name__:
            found[key] = list(inspect.signature(value).parameters)
        elif inspect.isclass(value) and value.__module__ == module.__name__:
            found[key] = list(value.__dataclass_fields__)
    return found


def test_every_function_and_class_kept_its_parameters_in_one_place():
    found = {name: _defined(_module(name)) for name in MODULES}
    assert found == BEFORE
    names = [key for defined in found.values() for key in defined]
    assert len(names) == len(set(names)) == 10


def test_sync_keeps_every_method():
    sync = _module("mailbox_sync").Sync
    own = {key: list(inspect.signature(value).parameters) for key, value in vars(sync).items()
           if inspect.isfunction(value) and not key.startswith("__")}  # без __init__/__repr__ dataclass
    assert own == SYNC_METHODS


def test_constants_live_where_they_are_read():
    for name, expected in CONSTANTS.items():
        assert expected <= set(vars(_module(name))), name
    assert _module("mailbox_sync").MAX_PER_RUN >= 1 and _module("mailbox_poll").POLL_S >= 5


def test_each_module_is_short():
    for name in MODULES:
        path = Path(inspect.getfile(_module(name)))
        assert len(path.read_text(encoding="utf-8").splitlines()) <= 200, name


def test_no_import_cycle_and_nothing_imports_the_entry_point():
    graph = {}
    for name in MODULES:
        targets = set()
        for node in _tree(name).body:   # только верхний уровень: импорт внутри функции не в счёт
            if isinstance(node, ast.ImportFrom) and node.module == PACKAGE:
                targets |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith(f"{PACKAGE}."):
                targets.add(node.module.removeprefix(f"{PACKAGE}."))
        graph[name] = targets & set(MODULES)
    assert all("poller" not in targets for targets in graph.values())

    def reach(start, seen):
        for nxt in graph[start]:
            assert nxt not in seen, f"цикл через {nxt}"
            reach(nxt, seen | {nxt})

    for name in MODULES:
        reach(name, {name})


def test_patched_names_are_read_by_the_module_itself():
    """monkeypatch.setattr(module, name) действует, только если модуль читает это имя у себя."""
    for name, patched in PATCHED.items():
        loads = {node.id for node in ast.walk(_tree(name))
                 if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
        assert patched <= loads, (name, patched - loads)


def test_poller_neither_defines_nor_reexports_moved_names():
    poller = _module("poller")
    moved = {"filter_new_ids", "build_query", "Sync", "_access_token", "_retry_delay", "CURSOR_OVERLAP",
             "MAX_PER_RUN", "decrypt", "refresh_access", "insert_events", "_format_event",
             "fetch_full_messages", "attachment_blocks", "mark_account_failed", "mark_account_polled",
             "TokenRevoked", "ScopeInsufficient"}
    assert not moved & set(vars(poller))


def test_new_modules_ship_in_the_service_image():
    package = SERVICE / "src" / PACKAGE
    for name in MODULES:
        assert Path(inspect.getfile(_module(name))).resolve() == (package / f"{name}.py").resolve()
    dockerfile = (SERVICE / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY services/ingestor-gmail/src/ ./src/" in dockerfile
    assert 'CMD ["python", "-m", "ingestor_gmail.poller"]' in dockerfile
    assert 'packages = ["src/ingestor_gmail"]' in (SERVICE / "pyproject.toml").read_text(encoding="utf-8")
    assert not (VERA3 / ".dockerignore").exists() and not (SERVICE / ".dockerignore").exists()
