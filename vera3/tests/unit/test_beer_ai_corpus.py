"""Research metadata must not turn missing metrics into measured performance."""
from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "beer_ai_corpus.py"
_SPEC = importlib.util.spec_from_file_location("beer_ai_corpus", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
corpus = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(corpus)


def test_supplied_corpus_counts_and_digest() -> None:
    rows = corpus.read_corpus(corpus.CORPUS)
    report = corpus.summarize(rows)
    assert (report["rows"], report["candidates"]) == (191, 131)
    assert (report["observed_total_metrics"], report["observed_24h_views"]) == (47, 29)
    assert hashlib.sha256(corpus.CORPUS.read_bytes()).hexdigest() == (
        "9a54e4dd80e8a61e0d4718762acabe599ea24e0e40ace0f7e335ede05185f74f"
    )


def test_separate_windows_and_exclude_advertisements() -> None:
    rows = [
        dict(kind="editorial-candidate", id="1", views="100", reactions="5",
             **{"24hviews": "20"}),
        dict(kind="editorial-candidate", id="2", views="", reactions="",
             **{"24hviews": ""}),
        dict(kind="advertisement", id="3", views="1000", reactions="900",
             **{"24hviews": "1000"}),
    ]
    report = corpus.summarize(rows)
    assert report["median_total_views"] == 100
    assert report["median_24h_views"] == 20
    assert report["total_snapshot_ratios"] == [
        {"id": "1", "reactions_per_view_pct": 5.0}
    ]
    assert corpus.summarize([])["median_total_views"] is None


@pytest.mark.parametrize("change", [
    {"id": "bad"}, {"views": "-1"}, {"reactions": "null"},
    {"views": "10", "24hviews": "11"},
])
def test_invalid_metadata(tmp_path: Path, change: dict[str, str]) -> None:
    row = corpus.read_corpus(corpus.CORPUS)[0] | change
    path = tmp_path / "invalid.psv"
    path.write_text("|".join(corpus.FIELDS) + "\n" + "|".join(row.values()) + "\n")
    with pytest.raises(ValueError):
        corpus.read_corpus(path)


def test_duplicate_ids(tmp_path: Path) -> None:
    lines = corpus.CORPUS.read_text().splitlines()
    path = tmp_path / "duplicate.psv"
    path.write_text("\n".join([lines[0], lines[1], lines[1]]) + "\n")
    with pytest.raises(ValueError, match="duplicate"):
        corpus.read_corpus(path)


def test_zero_is_measured_but_not_a_ratio_denominator() -> None:
    report = corpus.summarize([
        dict(kind="editorial-candidate", id="1", views="0", reactions="0",
             **{"24hviews": "0"}),
    ])
    assert report["observed_total_metrics"] == 1
    assert report["observed_24h_views"] == 1
    assert report["median_24h_views"] == 0
    assert report["total_snapshot_ratios"] == []


@pytest.mark.parametrize("text", ["id|views\n1|10\n", "|extra", ""])
def test_bad_header(tmp_path: Path, text: str) -> None:
    path = tmp_path / "header.psv"
    path.write_text(text)
    with pytest.raises(ValueError, match="columns"):
        corpus.read_corpus(path)


@pytest.mark.parametrize("suffix", ["|extra", "missing"])
def test_malformed_row(tmp_path: Path, suffix: str) -> None:
    lines = corpus.CORPUS.read_text().splitlines()
    row = lines[1] + suffix if suffix.startswith("|") else "3305|date"
    path = tmp_path / "malformed.psv"
    path.write_text(lines[0] + "\n" + row + "\n")
    with pytest.raises(ValueError, match="Malformed"):
        corpus.read_corpus(path)


def test_manual_reviews_cover_candidates_once() -> None:
    path = corpus.CORPUS.with_name("manual-review.md")
    lines = [line for line in path.read_text().splitlines() if line.startswith("| [")]
    ids = [line.split("]", 1)[0].split("[", 1)[1] for line in lines]
    candidates = {
        row["id"] for row in corpus.read_corpus(corpus.CORPUS)
        if row["kind"] == "editorial-candidate"
    }
    assert len(ids) == len(set(ids))
    assert set(ids) == candidates
    assert all(
        line.split("|")[2].strip() in {"принять", "исключить", "контекст"}
        for line in lines
    )
