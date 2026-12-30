"""Разбор писем Финансов разделён на модули: набор внешних функций и их параметры прежние, старого модуля нет."""
from __future__ import annotations

import importlib
import importlib.util
import inspect
from pathlib import Path

MODULES = ("letter_words", "letter_query", "letter_parts", "letter_extract", "letter_fold",
           "letter_decisions", "letter_read", "budget_agent")
#: Внешние функции и класс прежнего `sources.py` и их параметры.
SURFACE = {
    "enabled": [], "permitted": [], "with_money": [], "query": [], "received": ["left", "right"],
    "month_letters": ["start", "end", "book"], "new_bank_letters": ["start", "end", "since"],
    "extract": ["row", "chats", "own"],
    "place_quotes": ["items"], "foreign": ["item"], "fold": ["items", "decided"],
    "group_key": ["item", "record"], "bind_recipient": ["item", "code"], "rule_for": ["item", "record", "state"],
    "merge_evidence": ["merged", "item"], "signature": ["item"], "moved": ["item"], "saved_ids": ["rows"],
    "known_signatures": ["rows"], "proposal": ["key"], "folded": ["rows", "chats", "own", "book", "posted"],
    "posted_proofs": ["rows"], "collect": ["month", "before"], "BudgetAgent": [],
}
AGENT = {"profile": [], "_gaps": ["left", "right"], "_batch": ["stmt", "before", "size"],
         "review": ["month", "before", "size", "rows"]}


def _own(module) -> dict[str, object]:
    return {name: value for name, value in vars(module).items()
            if (inspect.isfunction(value) or inspect.isclass(value)) and value.__module__ == module.__name__}


def test_public_functions_are_the_same_and_live_in_one_place():
    found: dict[str, str] = {}
    for name in MODULES:
        module = importlib.import_module(f"dashboard.console.finance.{name}")
        for key, value in _own(module).items():
            assert key not in found, f"{key}: {found.get(key)} и {name}"
            found[key] = name
            if not key.startswith("_") and key != "BudgetAgent":
                assert list(inspect.signature(value).parameters) == SURFACE[key], key
    assert {k for k in found if not k.startswith("_")} == set(SURFACE)
    from dashboard.console.finance.budget_agent import PAGE, BudgetAgent

    assert PAGE == 200
    methods = {k: list(inspect.signature(v).parameters) for k, v in vars(BudgetAgent).items()
               if isinstance(v, staticmethod)}
    assert methods == AGENT


def test_old_module_is_gone_and_parts_stay_small():
    assert importlib.util.find_spec("dashboard.console.finance.sources") is None
    for name in MODULES:
        path = Path(importlib.import_module(f"dashboard.console.finance.{name}").__file__)
        assert len(path.read_text(encoding="utf-8").splitlines()) <= 200, name
