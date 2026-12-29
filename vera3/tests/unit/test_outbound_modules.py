"""Отправка от имени владельца после разделения: прежний набор внешних имён, без переходников и кругов."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest
from vera_shared.office import (
    outbound,
    outbound_journal,
    outbound_message,
    outbound_owner,
)

VERA3 = Path(__file__).resolve().parents[2]
MODULES = {"outbound": outbound, "outbound_journal": outbound_journal,
           "outbound_message": outbound_message, "outbound_owner": outbound_owner}
# Внешние имена outbound.py до разделения (этап 8 пульта).
BEFORE = {
    "KIND", "DUET", "DOT", "CHECKERS", "CHECK_LIFE", "PREPARED", "CHECKED", "REFUSED", "STARTED",
    "SENT", "FAILED", "UNKNOWN", "OUTCOMES", "MAX_LABEL", "MAX_NOTE", "CHANNELS",
    "SendRefused", "Actor", "Message", "Card", "coordinator", "message_digest", "telegram_link",
    "confirm_code", "find", "words_of", "earlier_uncertain", "earlier_sent", "exists",
    "prepare", "check", "start", "finish", "record_direct",
    # Zalo request_id (карточка muai-office-v6-zalo-outbound-request-dedupe-20261227).
    "ZALO", "request_fingerprint", "prepare_request",
    # Личный WhatsApp (карточка muai-whatsapp-mcp-owner-tools-20261230).
    "WHATSAPP", "SERVER_SENT",
}
STEPS = {"prepare", "prepare_request", "check", "start", "finish", "record_direct"}


def _tree(name: str) -> ast.Module:
    return ast.parse(Path(MODULES[name].__file__).read_text(encoding="utf-8"))


def _defined(name: str) -> set[str]:
    """Имена, которые модуль объявляет сам, а не получает импортом."""
    found: set[str] = set()
    for node in _tree(name).body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            found.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                elts = target.elts if isinstance(target, ast.Tuple) else [target]
                found |= {t.id for t in elts if isinstance(t, ast.Name)}
    return {n for n in found if not n.startswith("_")}


def _siblings(name: str) -> set[str]:
    """Какие из модулей отправки импортирует этот модуль."""
    used: set[str] = set()
    for node in ast.walk(_tree(name)):
        if isinstance(node, ast.ImportFrom) and node.module:
            used |= {node.module.rsplit(".", 1)[-1]} & set(MODULES)
            if node.module == "vera_shared.office":
                used |= {a.name for a in node.names} & set(MODULES)
    return used


def test_the_outer_names_are_the_same_and_each_lives_in_one_module():
    defined = {name: _defined(name) for name in MODULES}
    together = [n for names in defined.values() for n in names]
    assert len(together) == len(set(together)), "an outer name is declared twice"
    assert set(together) == BEFORE
    assert defined["outbound"] == STEPS


@pytest.mark.parametrize("name", sorted(MODULES))
def test_every_outer_name_is_reachable_where_it_is_declared(name):
    for attr in _defined(name):
        assert getattr(MODULES[name], attr) is not None


def test_no_circular_imports():
    order = ["outbound_message", "outbound_journal", "outbound_owner", "outbound"]
    for i, name in enumerate(order):
        assert _siblings(name) <= set(order[:i]), name


def test_callers_reach_each_name_where_it_is_declared():
    """Only the shared owner-send modules are subject to this import contract."""
    package = "vera_shared.office"
    owner_package_dir = VERA3 / "shared" / "vera_shared" / "office"
    declared = {name: _defined(name) for name in MODULES}
    for root in ("services", "shared", "tests", "scripts"):
        for path in (VERA3 / root).rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            if package not in source and path.parent != owner_package_dir:
                continue
            nodes = list(ast.walk(ast.parse(source, filename=str(path))))
            imported = {}
            for node in nodes:
                if isinstance(node, ast.ImportFrom) and (
                    node.module == package
                    or (node.level == 1 and node.module is None and path.parent == owner_package_dir)
                ):
                    imported.update({a.asname or a.name: a.name for a in node.names if a.name in MODULES})
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith(package + "."):
                            name = alias.name.removeprefix(package + ".")
                            if name in MODULES:
                                imported[alias.asname or alias.name] = name
            if not imported:
                continue
            for node in nodes:
                if isinstance(node, ast.Attribute) and not node.attr.startswith("_"):
                    target = imported.get(ast.unparse(node.value))
                    if target:
                        assert node.attr in declared[target], f"{path}: {target}.{node.attr}"
