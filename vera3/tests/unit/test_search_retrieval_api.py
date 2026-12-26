"""Разделение retrieval.py (пульт, этап 8): внешние функции и константы выборки
кандидатов те же, что до разделения, — изменилось только, в каком модуле они живут."""
from __future__ import annotations

import inspect
from pathlib import Path

import pytest
from brain_search import (
    pipeline,
    retrieval,
    retrieval_exact,
    retrieval_primary,
    retrieval_select,
    search_service,
    transcripts,
)

MODULES = (retrieval, retrieval_select, retrieval_primary, retrieval_exact, transcripts)

#: публичные функции и классы прежнего retrieval.py и где они теперь
PUBLIC = {
    "fetch_candidates": retrieval,
    "Candidates": retrieval_select,
    "fill_transcripts": transcripts,
}


def _defined_public(module) -> set[str]:
    return {name for name, obj in vars(module).items()
            if not name.startswith("_")
            and (inspect.isfunction(obj) or inspect.isclass(obj))
            and obj.__module__ == module.__name__}


def test_public_functions_are_the_same_set():
    found = {name: module for module in MODULES for name in _defined_public(module)}
    assert found == PUBLIC


def test_public_signatures_are_unchanged():
    fetch = inspect.signature(retrieval.fetch_candidates)
    assert [(p.name, p.kind, p.default is inspect.Parameter.empty)
            for p in fetch.parameters.values()] == [
        ("ts_query", inspect.Parameter.KEYWORD_ONLY, True),
        ("acc_words", inspect.Parameter.KEYWORD_ONLY, True),
        ("time_range", inspect.Parameter.KEYWORD_ONLY, True),
        ("project", inspect.Parameter.KEYWORD_ONLY, True),
        ("q_vec", inspect.Parameter.KEYWORD_ONLY, True),
        ("limit", inspect.Parameter.KEYWORD_ONLY, True),
        ("source", inspect.Parameter.KEYWORD_ONLY, False),
        ("links", inspect.Parameter.KEYWORD_ONLY, False),
        ("exact_event_ids", inspect.Parameter.KEYWORD_ONLY, False),
        ("tickets", inspect.Parameter.KEYWORD_ONLY, False),
        ("title", inspect.Parameter.KEYWORD_ONLY, False),
        ("phrase", inspect.Parameter.KEYWORD_ONLY, False),
        ("budget", inspect.Parameter.KEYWORD_ONLY, False),
    ]
    assert inspect.iscoroutinefunction(retrieval.fetch_candidates)
    assert list(inspect.signature(transcripts.fill_transcripts).parameters) == [
        "found", "top", "phrase"]
    assert inspect.iscoroutinefunction(transcripts.fill_transcripts)
    assert [f.name for f in retrieval_select.Candidates.__dataclass_fields__.values()] == [
        "rows", "mode", "acc_words", "title_found"]


def test_limits_keep_their_values():
    assert retrieval_select.CANDIDATE_POOL == 200
    assert retrieval_select.RECENT_FALLBACK == 30
    assert transcripts.TRANSCRIPT_AROUND == 200
    assert transcripts.TRANSCRIPT_CHUNK == 4
    assert (transcripts.START_SEL, transcripts.STOP_SEL) == ("\ue000", "\ue001")


@pytest.mark.parametrize("caller", [pipeline, search_service])
def test_callers_use_the_real_modules(caller):
    """Без переходников: вызывающие держат те же объекты, что определены в модулях."""
    assert caller.fetch_candidates is retrieval.fetch_candidates
    assert caller.fill_transcripts is transcripts.fill_transcripts
    assert caller.Candidates is retrieval_select.Candidates
    assert not hasattr(retrieval, "__all__")


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__)
def test_each_module_fits_the_size_limit(module):
    lines = Path(module.__file__).read_text(encoding="utf-8").splitlines()
    assert 0 < len(lines) <= 200
