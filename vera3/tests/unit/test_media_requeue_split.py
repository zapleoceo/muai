"""Пульт, этап 8: уход за очередью медиа разделён по модулям, набор функций, параметры и ключи прежние."""
from __future__ import annotations

import ast
import inspect
from datetime import timedelta
from pathlib import Path

import pytest
from vera_shared import (
    media_requeue,
    media_requeue_measure,
    media_requeue_review,
    media_requeue_rows,
    media_requeue_top_up,
)

MODULES = (media_requeue, media_requeue_measure, media_requeue_review, media_requeue_rows,
           media_requeue_top_up)
#: Каждая функция прежнего media_requeue.py и единственный модуль, где она теперь объявлена.
PLACES = {
    "_rows": media_requeue_rows, "_retag": media_requeue_rows,
    "_verdicts": media_requeue_review, "sweep": media_requeue_review, "revisit": media_requeue_review,
    "top_up": media_requeue_top_up,
    "measure": media_requeue_measure,
    "_due": media_requeue, "run": media_requeue, "_steps": media_requeue,
}
#: Внешние функции прежнего модуля: имена, виды и умолчания параметров.
SIGNATURES = {
    "sweep": [("min_own", "POSITIONAL_OR_KEYWORD", None), ("dry_run", "POSITIONAL_OR_KEYWORD", None)],
    "revisit": [("min_own", "POSITIONAL_OR_KEYWORD", None), ("dry_run", "POSITIONAL_OR_KEYWORD", None)],
    "top_up": [("min_own", "POSITIONAL_OR_KEYWORD", None), ("dry_run", "POSITIONAL_OR_KEYWORD", None)],
    "measure": [("min_own", "POSITIONAL_OR_KEYWORD", None), ("dry_run", "POSITIONAL_OR_KEYWORD", None)],
    "run": [("dry_run", "KEYWORD_ONLY", False), ("only_if_due", "KEYWORD_ONLY", False)],
    "_rows": [("sql", "POSITIONAL_OR_KEYWORD", None), ("_expanding", "POSITIONAL_OR_KEYWORD", ()),
              ("params", "VAR_KEYWORD", None)],
    "_retag": [("ids", "POSITIONAL_OR_KEYWORD", None), ("status", "KEYWORD_ONLY", None),
               ("drop_keys", "KEYWORD_ONLY", ()), ("set_meta", "KEYWORD_ONLY", None)],
    "_verdicts": [("rows", "POSITIONAL_OR_KEYWORD", None), ("min_own", "POSITIONAL_OR_KEYWORD", None)],
    "_steps": [("dry_run", "POSITIONAL_OR_KEYWORD", None)],
}
#: Кто из частей кого импортирует. Граф без петель: снизу чтение, сверху запуск.
IMPORTS = {
    "media_requeue_rows": set(),
    "media_requeue_review": {"media_requeue_rows"},
    "media_requeue_top_up": {"media_requeue_review", "media_requeue_rows"},
    "media_requeue_measure": {"media_requeue_rows"},
    "media_requeue": {"media_requeue_measure", "media_requeue_review", "media_requeue_top_up"},
}


def _own(module) -> set[str]:
    return {name for name, fn in inspect.getmembers(module, inspect.isfunction) if fn.__module__ == module.__name__}


def _short(module) -> str:
    return module.__name__.rsplit(".", 1)[-1]


def test_every_former_function_lives_in_exactly_one_module():
    found = {name: module for module in MODULES for name in _own(module)}
    assert {name: m.__name__ for name, m in found.items()} == {name: m.__name__ for name, m in PLACES.items()}
    assert sum(len(_own(module)) for module in MODULES) == len(PLACES)
    assert {name for name in found if not name.startswith("_")} == {"sweep", "revisit", "top_up", "measure", "run"}


def test_no_module_forwards_a_function_of_another():
    names = {module.__name__ for module in MODULES}
    for module in MODULES:
        for name, fn in inspect.getmembers(module, inspect.isfunction):
            assert fn.__module__ not in names - {module.__name__}, f"{module.__name__}.{name}"


@pytest.mark.parametrize("name", sorted(SIGNATURES))
def test_signatures_are_unchanged(name):
    params = inspect.signature(getattr(PLACES[name], name)).parameters.values()
    assert [(p.name, p.kind.name, None if p.default is p.empty else p.default) for p in params] == SIGNATURES[name]


def test_keys_lock_and_timings_are_unchanged():
    assert media_requeue.REQUEUE_LOCK_KEY == 7_340_043
    assert media_requeue.LAST_RUN_KEY == "media_requeue_at"
    assert timedelta(hours=3) == media_requeue.EVERY
    assert media_requeue_rows.SCAN_S == 300
    assert media_requeue_measure.BACKLOG_TOTAL_KEY == "media_backlog_total"
    assert media_requeue_measure.BACKLOG_LEFT_KEY == "media_backlog_left"
    source = Path(media_requeue_top_up.__file__).read_text(encoding="utf-8")
    assert 'os.environ.get("VERA_MEDIA_QUEUE_TARGET", "800")' in source


@pytest.mark.parametrize("module", MODULES, ids=_short)
def test_sibling_imports_form_no_cycle(module):
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    siblings = {alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                and node.module == "vera_shared" for alias in node.names
                if alias.name.startswith("media_requeue")}
    siblings |= {node.module.rsplit(".", 1)[-1] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                 and (node.module or "").startswith("vera_shared.media_requeue")}
    assert siblings == IMPORTS[_short(module)]


@pytest.mark.parametrize("module", MODULES, ids=_short)
def test_each_module_is_short_and_not_empty(module):
    lines = Path(module.__file__).read_text(encoding="utf-8").splitlines()
    assert 0 < len(lines) <= 200 and _own(module)
