"""Пульт, этап 8: запросы Финансиста разделены по модулям, набор внешних функций и их параметры прежние."""
import importlib
import importlib.util
import inspect
import re
from pathlib import Path

VERA3 = Path(__file__).resolve().parents[2]
PACKAGE = "vera_shared.finance"
# Внешние функции прежнего общего модуля запросов: модуль → имя → параметры.
FUNCTIONS = {
    "explain_view": {
        "enabled": [],
        "storage_available": ["s"],
        "explanation_join": ["available"],
        "explanation_field": ["column", "available"],
        "narrowed_rules": ["s", "rules"],
        "explanation_of": ["tx_id"],
        "visible_explanations": ["tx_ids", "refs"],
        "owner_answer": ["tx_id"],
    },
    "explain_questions": {
        "for_next": ["name"],
    },
    "explain_owner_rules": {
        "learning_ready": [],
        "rules": [],
        "revoked": [],
        "revoke_rule": ["rule_id"],
        "narrow_rule": ["rule_id", "narrowed"],
        "rule_history": ["limit"],
    },
    "explain_answers": {
        "rule_key": ["name", "account_id", "direction", "currency", "op_type"],
        "add_rule": ["pattern", "explanation", "direction", "currency", "account_id", "source_ref", "answered_at"],
        "add_answer": ["s", "tx", "explanation", "answered_at"],
        "owner_edit": ["tx_id", "explanation"],
    },
    "explain_write": {
        "code_ready": ["tx_ids", "refusal"],
        "write_code": ["tx_ids", "explanation", "rule", "refs", "refusal"],
        "agent_text": ["kind", "category", "amount"],
        "write_agent": ["s", "tx", "kind", "explanation", "refs", "remember"],
        "undone": ["tx_ids"],
        "rollback": ["run_id"],
    },
    "explain_pass": {
        "run_rules": ["refs", "limit", "confirmed", "run_id", "answers_only"],
        "apply_rules_to": ["tx_id", "refs", "run_id"],
    },
}
CONSTANTS = {
    "explain_view": {"OWNER_ANSWER"},
    "explain_questions": {"PATTERN_MAX", "SHOP"},
    "explain_owner_rules": {"LEARNED"},
    "explain_write": {"LOCK_SCOPE"},
    "explain_pass": {"LOOKBACK_LIMIT", "RefsProvider"},
}
OLD = "explain" + "_repo"  # имя по частям: поиск ниже не находит этот файл


def _own_functions(module):
    return {name: list(inspect.signature(obj).parameters) for name, obj in vars(module).items()
            if inspect.isfunction(obj) and obj.__module__ == module.__name__ and not name.startswith("_")}


def test_every_external_function_kept_its_place_and_parameters():
    for name, expected in FUNCTIONS.items():
        assert _own_functions(importlib.import_module(f"{PACKAGE}.{name}")) == expected, name
    names = [function for functions in FUNCTIONS.values() for function in functions]
    assert len(names) == len(set(names)) == 27  # каждая функция ровно в одном модуле


def test_constants_moved_with_their_functions():
    for name, expected in CONSTANTS.items():
        module = importlib.import_module(f"{PACKAGE}.{name}")
        assert expected <= set(vars(module)), name


def test_each_module_is_short():
    for name in FUNCTIONS:
        path = Path(importlib.import_module(f"{PACKAGE}.{name}").__file__)
        assert len(path.read_text(encoding="utf8").splitlines()) <= 200, name


def test_the_old_module_is_gone_and_nobody_imports_it():
    assert importlib.util.find_spec(f"{PACKAGE}.{OLD}") is None
    word = re.compile(rf"\b{OLD}\b")
    found = []
    for root in ("services", "shared", "scripts", "tests"):
        for path in (VERA3 / root).rglob("*.py"):
            if {"node_modules", ".venv", "site-packages"} & set(path.parts):
                continue
            if word.search(path.read_text(encoding="utf8", errors="ignore")):
                found.append(str(path.relative_to(VERA3)))
    assert found == []
