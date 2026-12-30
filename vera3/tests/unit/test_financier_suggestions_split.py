"""Пульт, этап 8: предложения и разбор одной операции Финансиста разделены по модулям, набор внешних имён прежний."""
import ast
import importlib
import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest

VERA3 = Path(__file__).resolve().parents[2]
PACKAGE = "dashboard.console.financier"
# Внешние функции прежних `suggestions.py` и `review.py`: модуль → имя → параметры.
FUNCTIONS = {
    "suggestions": {
        "fingerprint": ["parts"],
        "suggest": ["kind", "key", "payload", "tx_id", "target_id", "confidence"],
        "available": ["kind", "key", "tx_id", "target_id", "_"],
        "spoken_for": ["kind", "tx_id"],
        "apply": ["write"],
        "content_mark": ["row"],
        "reject": ["suggestion_id", "by", "seen", "check"],
        "ask_owner": ["tx_id", "payload"],
        "withdraw": ["kind", "key"],
        "rule_offer": ["tx_id", "rule"],
        "open_list": ["limit"],
        "open_with": ["kind", "prefix", "after", "limit"],
        "count": ["kind"],
    },
    "suggestion_groups": {
        "group_open": ["similar", "kinds"],
        "widen_group": ["similar", "kinds"],
        "answer_key": ["group", "explanation"],
        "rejections": ["keys"],
        "share_answer": ["group", "answer"],
    },
    "review_memory": {
        "pause": ["attempts"],
        "resting": ["attempts", "since", "now"],
        "failing": ["memory", "now"],
        "rest_sql": ["alias"],
        "rest_params": ["now"],
        "remember_receipts": ["tx_id", "event_ids", "print_"],
        "reviewed_by_code": ["subjects"],
        "seen": ["subject"],
        "seen_at": ["subjects"],
        "failure_subject": ["tx_id"],
        "settled_before": ["subjects", "moment"],
        "forget": ["subjects"],
        "settled": ["memory", "print_"],
        "remember": ["subject", "print_", "outcome", "at"],
    },
    "review_assess": {
        "tx_print": ["tx"],
        "finance_policy": [],
        "assess": ["tx", "ctx"],
    },
    "review_propose": {
        "propose": ["tx", "found"],
    },
    "review": {
        "model_event": ["tx", "found", "similar", "accounts"],
        "settle": ["tx", "found", "mark", "at"],
        "join_group": ["tx", "refs", "similar"],
        "review_tx": ["tx", "ctx", "engine"],
    },
}
# Прежняя внутренняя функция, которую теперь зовёт соседний модуль: тело то же, имя без «_».
SHARED = {"review_assess": {"tx_day": ["tx"]}}  # была review._tx_day
CLASSES = {"suggestions": {"Changed"}, "suggestion_groups": {"GroupAnswer"}, "review_assess": {"Assessment"}}
# Константы и внутренние функции: ровно в одном месте.
OWNED = {
    "KINDS": "suggestions", "RULE_PREFIX": "suggestions", "_insert": "suggestions",
    "_about": "suggestion_groups",
    "_STEPS": "review_memory", "_core": "review_memory",
    "PLAN_HORIZON": "review_assess", "_plan_candidate": "review_assess", "_vera_check": "review_assess",
    "_claimed": "review_assess",
    "PLAN_CONFIDENCE": "review_propose", "RECEIPT_CONFIDENCE": "review_propose", "_suggest": "review_propose",
    "_ask_undone": "review_propose",
    "_hand_over": "review", "_ask_rest": "review",
}
FORMER = {"suggestions": ("suggestions", "suggestion_groups", "review_memory"),
          "review": ("review", "review_assess", "review_propose")}


def _module(name):
    return importlib.import_module(f"{PACKAGE}.{name}")


def _own(module, kind):
    return {name: obj for name, obj in vars(module).items()
            if kind(obj) and obj.__module__ == module.__name__ and not name.startswith("_")}


def test_every_external_function_kept_its_parameters_and_lives_in_one_module():
    for name, expected in FUNCTIONS.items():
        found = {fn: list(inspect.signature(obj).parameters) for fn, obj in _own(_module(name), inspect.isfunction).items()}
        assert found == {**expected, **SHARED.get(name, {})}, name
        assert set(_own(_module(name), inspect.isclass)) == CLASSES.get(name, set()), name
    for old, parts in FORMER.items():
        names = [function for part in parts for function in FUNCTIONS[part]]
        assert len(names) == len(set(names)) == {"suggestions": 32, "review": 8}[old]  # прежние 27 и 8, плюс пять функций паузы после сбоя


def test_no_module_passes_on_names_of_another():
    """Переходников нет: функция, класс, константа доступны только там, где определены."""
    mine = {name: set(FUNCTIONS[name]) | set(SHARED.get(name, {})) | CLASSES.get(name, set())
            | {k for k, v in OWNED.items() if v == name} for name in FUNCTIONS}
    moved = set().union(*mine.values())
    for name in FUNCTIONS:
        assert (moved - mine[name]) & set(vars(_module(name))) == set(), name
    for constant, owner in OWNED.items():
        assert [name for name in FUNCTIONS if constant in vars(_module(name))] == [owner], constant


def test_each_module_is_short():
    for name in FUNCTIONS:
        assert len(Path(_module(name).__file__).read_text(encoding="utf8").splitlines()) <= 200, name


def _stale(tree, old, left):
    """Обращения к перенесённым именам через прежний модуль: `old.name`, `x.old.name`, `from …old import name` и
    подмена `setattr(old, "name", …)` или `setattr(x.old, "name", …)`: без этого имени она падает или проходит вхолостую."""
    bound, modules = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == f"{PACKAGE}.{old}":
            yield from (alias.name for alias in node.names if alias.name not in left)
        elif isinstance(node, ast.ImportFrom) and node.module == PACKAGE:
            modules |= {alias.asname or alias.name for alias in node.names}
            bound |= {alias.asname or alias.name for alias in node.names if alias.name == old}

    def is_old(value):
        through = (isinstance(value, ast.Attribute) and value.attr == old
                   and isinstance(value.value, ast.Name) and value.value.id in modules)
        return (isinstance(value, ast.Name) and value.id in bound) or through

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr not in left and is_old(node.value):
            yield node.attr
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setattr"
              and len(node.args) > 1 and is_old(node.args[0]) and isinstance(node.args[1], ast.Constant)
              and node.args[1].value not in left):
            yield node.args[1].value


def test_nobody_reaches_moved_names_through_the_old_module():
    left = {old: set(vars(_module(old))) for old in FORMER}  # что осталось в прежнем модуле, то и доступно
    found = []
    for root in ("services", "shared", "scripts", "tests"):
        for path in (VERA3 / root).rglob("*.py"):
            if {"node_modules", ".venv", "site-packages"} & set(path.parts):
                continue
            text = path.read_text(encoding="utf8", errors="ignore")
            if PACKAGE not in text:
                continue
            tree = ast.parse(text)
            found += [f"{path.name}:{old}.{name}" for old in FORMER for name in _stale(tree, old, left[old])]
    assert found == []


@pytest.mark.asyncio
async def test_patches_in_the_new_places_reach_the_review(monkeypatch):
    """`review_tx` зовёт соседей через их модули: подмена там, где функция определена, и срабатывает."""
    review, assess, memory = _module("review"), _module("review_assess"), _module("review_memory")
    found = SimpleNamespace(out={"skipped": False, "bank_rule": None}, linked=[{"event_id": 3}], print="p")
    calls = []

    async def assessed(tx, ctx):
        calls.append(("assess", tx["id"], ctx))
        return found

    async def seen(subject):
        calls.append(("seen", subject))
        return {"outcome": "done", "fingerprint": "d:p", "attempts": 0}

    async def receipts(tx_id, event_ids, print_):
        calls.append(("receipts", tx_id, event_ids, print_))

    async def bank(tx, named):
        calls.append(("bank", tx["id"], named))

    monkeypatch.setattr(assess, "assess", assessed)
    monkeypatch.setattr(memory, "seen", seen)
    monkeypatch.setattr(memory, "remember_receipts", receipts)
    monkeypatch.setattr(_module("bank_rule"), "remember", bank)
    assert (await review.review_tx({"id": 7}, "ctx"))["skipped"] is True
    assert calls == [("assess", 7, "ctx"), ("seen", "tx:7"), ("receipts", 7, {3}, "p"), ("bank", 7, None)]
    assert _module("engine_role").review_assess is assess and _module("engine_role").review_memory is memory
