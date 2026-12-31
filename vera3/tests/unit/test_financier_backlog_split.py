"""Пульт, этап 8: очередь Финансиста разделена по модулям, набор внешних функций и их параметры прежние."""
import importlib
import inspect
import re
from pathlib import Path

import pytest

VERA3 = Path(__file__).resolve().parents[2]
PACKAGE = "dashboard.console.financier"
# Внешние функции прежнего общего модуля очереди: модуль → имя → параметры.
FUNCTIONS = {
    "backlog_state": {
        "state": [],
        "save_state": ["body"],
    },
    "backlog_queue": {
        "due": ["refs", "version", "now", "fresh", "after", "limit", "skip", "paired", "banked", "only"],
        "progress": ["refs", "version", "now", "paired", "banked"],
    },
    "backlog_reads": {
        "unexplained": ["refs"],
        "unnamed": ["refs", "after", "limit"],
        "operations": ["refs", "named", "only"],
    },
    "backlog_groups": {
        "one_reading": [],
        "groups": ["refs"],
    },
    "backlog_answers": {
        "answers": ["refs"],
        "settled_alone": ["tx"],
        "remainder": ["refs", "tx"],
        "similar": ["refs", "tx", "offered"],
        "summary": ["found"],
    },
}
# Прежние внутренние функции, которые теперь зовут из соседнего модуля: тела те же, имена без «_».
SHARED = {
    "backlog_reads": {
        "ruled_ids": ["refs", "only"],  # был _by_rules
        "without_rules": ["refs"],
        "known_column": [],  # был _known
        "bind_lists": ["sql", "params"],  # был _bound
    },
    "backlog_groups": {
        "group_rows": ["refs", "tx"],  # был _group
    },
}
# Состояние уровня модуля: ровно в одном месте.
OWNED = {"STATE": "backlog_state", "DOCUMENT_DAYS": "backlog_queue", "FROM": "backlog_reads", "ONLY": "backlog_reads",
         "_LISTS": "backlog_reads", "_members": "backlog_groups"}


def _module(name):
    return importlib.import_module(f"{PACKAGE}.{name}")


def _own_functions(module):
    return {name: list(inspect.signature(obj).parameters) for name, obj in vars(module).items()
            if inspect.isfunction(obj) and obj.__module__ == module.__name__ and not name.startswith("_")}


def test_every_external_function_kept_its_parameters_and_lives_in_one_module():
    for name, expected in FUNCTIONS.items():
        assert _own_functions(_module(name)) == {**expected, **SHARED.get(name, {})}, name
    names = [function for functions in (*FUNCTIONS.values(), *SHARED.values()) for function in functions]
    assert len(names) == len(set(names)) == 19
    assert sum(len(functions) for functions in FUNCTIONS.values()) == 14  # столько было у прежнего модуля


def test_no_module_passes_on_names_of_another():
    """Переходников нет: функция, константа и состояние доступны только там, где определены.

    Единственное исключение — части запроса, которые очередь сама вставляет в свой SQL."""
    used = {"backlog_queue": {"FROM", "bind_lists", "known_column"}}
    moved = {name for functions in (*FUNCTIONS.values(), *SHARED.values()) for name in functions} | set(OWNED)
    for name in FUNCTIONS:
        mine = set(FUNCTIONS[name]) | set(SHARED.get(name, {})) | {k for k, v in OWNED.items() if v == name}
        assert (moved - mine) & set(vars(_module(name))) == used.get(name, set()), name
    assert "account_group" not in vars(_module("backlog_queue"))  # прежний переходник к `matching`
    assert _module("backlog_queue").FROM is _module("backlog_reads").FROM
    for constant, owner in OWNED.items():
        holders = [name for name in FUNCTIONS
                   if constant in vars(_module(name)) and constant not in used.get(name, set())]
        assert holders == [owner], constant


def test_each_module_is_short():
    for name in FUNCTIONS:
        path = Path(_module(name).__file__)
        assert len(path.read_text(encoding="utf8").splitlines()) <= 200, name


def test_nobody_reaches_moved_names_through_the_queue():
    word = re.compile(r"backlog_queue\.(\w+)")
    left = set(FUNCTIONS["backlog_queue"]) | {"get_session"}
    found = []
    for root in ("services", "shared", "scripts", "tests"):
        for path in (VERA3 / root).rglob("*.py"):
            if {"node_modules", ".venv", "site-packages"} & set(path.parts):
                continue
            found += [f"{path.name}:{m}" for m in word.findall(path.read_text(encoding="utf8", errors="ignore"))
                      if m not in left]
    assert found == []


@pytest.mark.asyncio
async def test_a_patch_of_the_reader_reaches_the_groups(monkeypatch):
    """Группы читают журнал через `backlog_reads.operations`: подмена в тестах там и срабатывает."""
    groups, calls = _module("backlog_groups"), []

    async def operations(refs, *, named, only=None):
        calls.append((sorted(refs), named, only))
        return []
    monkeypatch.setattr(_module("backlog_reads"), "operations", operations)
    assert await groups.groups({"mono:x"}) == {}
    assert await groups.group_rows({"mono:x"}, {"id": 1, "account_id": 1, "amount": "-1", "currency": "USD",
                                                "op_type": "card", "counterparty_raw": "Shop One"}) == []
    assert calls == [(["mono:x"], True, None)] * 2
