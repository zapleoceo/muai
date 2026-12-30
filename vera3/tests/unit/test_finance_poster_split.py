"""Загрузка из Poster разделена на модули: набор функций и их параметры прежние, каждая живёт в одном месте."""
from __future__ import annotations

import importlib
import inspect
from pathlib import Path

MODULES = ("poster_names", "poster_status", "poster_rows", "poster_overview", "poster_sync")
#: Функции прежнего `poster_sync.py`. Имена состояния чтения и `item` стали внешними: их зовут соседние модули.
SURFACE = {
    "poster_status": {"fresh": ["row"], "read_status": ["row", "rows", "ops"], "has": ["rows", "ops"],
                      "covers": ["row", "end"], "flow_status": ["op", "row", "rows", "owners"]},
    "poster_rows": {"item": ["row", "owner"], "propose": ["items", "others"]},
    "poster_overview": {"one": ["ident"], "decide": ["change"], "overview": ["through"]},
    "poster_sync": {"tick": [], "loop": []},
    "poster_names": {},
}
INNER = {"_shown", "_cash_order", "_note", "_funds", "_review", "_points", "_reconciled", "_save_balance", "_balance", "_save", "_end_ms", "_checks",
         "_retry", "_cashflow", "_read", "_history"}


def _own(module) -> dict[str, object]:
    return {name: value for name, value in vars(module).items()
            if inspect.isfunction(value) and value.__module__ == module.__name__}


def test_functions_are_the_same_and_live_in_one_place():
    inner: list[str] = []
    for name in MODULES:
        own = _own(importlib.import_module(f"dashboard.console.finance.{name}"))
        assert {k: list(inspect.signature(v).parameters) for k, v in own.items() if not k.startswith("_")} == SURFACE[name]
        inner += [k for k in own if k.startswith("_")]
    assert sorted(inner) == sorted(INNER)


def test_names_and_terms_are_the_same():
    from dashboard.console.finance import (
        poster,
        poster_names,
        poster_status,
        poster_sync,
    )

    assert (poster_names.SOURCE, poster_names.ACCOUNT, poster_names.CAFE_ACCOUNT, poster_names.CHECKS) == (
        "poster", "Депозит Veranda", "Veranda · заказы и выплаты", poster.CHECKS + ":history")
    assert (poster_sync.HOUR, poster_sync.RETRY, poster_sync.PAUSE, poster_sync.RETRIES) == (3600, 600, 1, 10)
    assert (poster_sync.BEGIN.isoformat(), poster_sync.WINDOW.days, poster_sync.OVERLAP.days) == ("2023-01-01", 366, 31)
    assert poster_status.FRESH.total_seconds() == 3 * 3600


def test_parts_stay_small():
    for name in MODULES:
        path = Path(importlib.import_module(f"dashboard.console.finance.{name}").__file__)
        assert len(path.read_text(encoding="utf-8").splitlines()) <= 200, name
