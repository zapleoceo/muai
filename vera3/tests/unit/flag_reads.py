"""Кто читает окружение: разбор исходников служб и общего кода для test_flags_registry."""
from __future__ import annotations

import ast
import gc
from collections.abc import Iterator
from contextlib import contextmanager
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
READERS = {"on", "mode", "text", "number"}
#: служба compose → пакеты её образа с собственным кодом
PACKAGES = {
    "gateway": ("gateway",), "mcp": ("vera_mcp",), "mcp-hub": ("vera_hub",), "brain-triage": ("brain_triage",),
    "brain-search": ("brain_search",), "bot-telegram": ("bot_telegram",), "ingestor-gmail": ("ingestor_gmail",),
    "ingestor-telegram": ("ingestor_telegram",), "ingestor-instagram": ("ingestor_instagram",),
    "ingestor-trello": ("ingestor_trello",), "ingestor-slack": ("ingestor_slack",),
    "ingestor-whatsapp": ("ingestor_whatsapp",), "ingestor-zalo": ("ingestor_zalo",),
    "media-worker": ("media_worker",), "dashboard": ("dashboard",), "dispatcher": ("server_dispatcher",),
    "finance": (),
}


@contextmanager
def _no_gc() -> Iterator[None]:
    """Деревья живут до конца: сборщик мусора обходил их снова и снова и занимал большую часть времени разбора."""
    was = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was:
            gc.enable()


@cache
@_no_gc()
def modules() -> dict[str, ast.Module]:
    """Имя модуля → дерево. Сам пакет переключателей не входит: читать окружение можно только ему."""
    found = {}
    for base in (ROOT / "shared", *(p / "src" for p in (ROOT / "services").iterdir() if (p / "src").is_dir())):
        for path in base.rglob("*.py"):
            name = ".".join(path.relative_to(base).with_suffix("").parts).removesuffix(".__init__")
            if name.partition(".")[0] != "tests" and not name.startswith("vera_shared.flags"):
                found[name] = ast.parse(path.read_text(encoding="utf-8"))
    return found


@cache
def _nodes(tree: ast.Module) -> tuple[ast.AST, ...]:
    return tuple(ast.walk(tree))


@cache
def constants() -> dict[str, dict[str, str]]:
    return {name: {node.targets[0].id: node.value.value for node in tree.body
                   if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                   and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)}
            for name, tree in modules().items()}


@cache
def _imported(module: str) -> dict[str, tuple[str, str]]:
    return {alias.asname or alias.name: (node.module, alias.name) for node in _nodes(modules()[module])
            if isinstance(node, ast.ImportFrom) and node.module for alias in node.names}


def _names(module: str, node: ast.expr) -> set[str]:
    """Имя переменной: строка, константа этого модуля, `from m import ENV` или `m.ENV`."""
    if isinstance(node, ast.Constant):
        return {node.value} if isinstance(node.value, str) else set()
    if isinstance(node, ast.Name):
        own = constants()[module].get(node.id)
        source, name = _imported(module).get(node.id, ("", ""))
        found = own or constants().get(source, {}).get(name)
    elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        found = constants().get(".".join(_imported(module).get(node.value.id, ("", ""))), {}).get(node.attr)
    else:
        found = None
    return {found} if found else set()


def _is_environ(node: ast.AST, aliases: frozenset[str] = frozenset()) -> bool:
    return any(isinstance(n, ast.Attribute) and n.attr == "environ"
               or isinstance(n, ast.Name) and (n.id == "environ" or n.id in aliases) for n in ast.walk(node))


def aliases(tree: ast.Module) -> frozenset[str]:
    """Другие имена окружения: `from os import getenv as g`, `env = os.environ`, `read = os.environ.get`."""
    found = set()
    for node in _nodes(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "os":
            found.update(a.asname or a.name for a in node.names if a.name in ("environ", "getenv"))
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Attribute) and (
                node.value.attr in ("environ", "getenv") or node.value.attr == "get" and _is_environ(node.value)):
            found.update(t.id for t in node.targets if isinstance(t, ast.Name))
    return frozenset(found)


@cache
@_no_gc()
def scan() -> tuple[dict[str, set[tuple[str, str]]], dict[str, set[str]], dict[str, set[str]]]:
    """(чтения через flags: модуль → {(функция, имя)}, прямые чтения окружения, любые обращения по ключу)."""
    through: dict[str, set[tuple[str, str]]] = {}
    direct: dict[str, set[str]] = {}
    keyed: dict[str, set[str]] = {}
    for module, tree in modules().items():
        known = aliases(tree)
        for node in _nodes(tree):
            if isinstance(node, ast.Call) and node.args and isinstance(node.func, ast.Name) and node.func.id in known:
                names = _names(module, node.args[0])
                direct.setdefault(module, set()).update(names)
                keyed.setdefault(module, set()).update(names)
                continue
            if isinstance(node, ast.Subscript):
                names, owner = _names(module, node.slice), node.value
            elif isinstance(node, ast.Call) and node.args and isinstance(node.func, ast.Attribute):
                names, owner = _names(module, node.args[0]), node.func.value
                if isinstance(owner, ast.Name) and owner.id == "flags" and node.func.attr in READERS:
                    through.setdefault(module, set()).update((node.func.attr, n) for n in names)
                    continue
                if node.func.attr == "getenv":
                    direct.setdefault(module, set()).update(names)
                if node.func.attr not in ("get", "getenv", "pop", "setdefault"):
                    continue
            else:
                continue
            if not names:
                continue
            keyed.setdefault(module, set()).update(names)
            if _is_environ(owner, known):
                direct.setdefault(module, set()).update(names)
    return through, direct, keyed


@cache
def _imports(module: str) -> frozenset[str]:
    found = set()
    for node in _nodes(modules()[module]):
        if isinstance(node, ast.Import):
            found.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.add(node.module)
            found.update(f"{node.module}.{a.name}" for a in node.names)
    return frozenset(n for n in found if n in modules())


@cache
def reachable(service: str) -> frozenset[str]:
    """Модули, которые служба может загрузить."""
    todo = [m for m in modules() if m.partition(".")[0] in PACKAGES[service]] or ["dashboard.console.finance.service"]
    seen = set(todo)
    while todo:
        for name in _imports(todo.pop()) - seen:
            seen.add(name)
            todo.append(name)
    return frozenset(seen)
