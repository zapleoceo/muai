"""Validate the supplied research metadata and report separate metric windows."""
from __future__ import annotations

import csv
import json
from pathlib import Path
from statistics import median

FIELDS = (
    "id|date|source|format|kind|topics|chars|hookchars|flags|views|24hviews|"
    "reactions|comments|forwards"
).split("|")
NUMBERS = ("chars", "hookchars", "views", "24hviews", "reactions", "comments", "forwards")
CORPUS = Path(__file__).resolve().parents[1] / (
    "docs/research/beer-ai-matrofailo/corpus.psv"
)


def read_corpus(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as source:
        reader = csv.DictReader(source, delimiter="|")
        if reader.fieldnames != FIELDS:
            raise ValueError("Unexpected corpus columns")
        rows = list(reader)
    seen: set[str] = set()
    for row in rows:
        ident = row["id"]
        if None in row or any(value is None for value in row.values()):
            raise ValueError(f"Malformed row {ident}")
        if not ident.isdecimal() or ident in seen:
            raise ValueError(f"Invalid or duplicate post ID {ident}")
        seen.add(ident)
        for field in NUMBERS:
            if row[field] and not row[field].isdecimal():
                raise ValueError(f"Invalid {field} for {ident}")
        if row["views"] and row["24hviews"]:
            if int(row["24hviews"]) > int(row["views"]):
                raise ValueError(f"24h views exceed total for {ident}")
    return rows


def summarize(rows: list[dict[str, str]]) -> dict[str, object]:
    candidates = [row for row in rows if row["kind"] == "editorial-candidate"]
    observed = [row for row in candidates if row["views"] and row["reactions"]]
    day = [row for row in candidates if row["24hviews"]]
    ratios = [
        {"id": row["id"], "reactions_per_view_pct":
         round(100 * int(row["reactions"]) / int(row["views"]), 4)}
        for row in observed if int(row["views"]) > 0
    ]
    return {
        "rows": len(rows), "candidates": len(candidates),
        "observed_total_metrics": len(observed), "observed_24h_views": len(day),
        "manual_acceptance": "not established by metadata",
        "median_total_views": median([int(row["views"]) for row in observed])
        if observed else None,
        "median_24h_views": median([int(row["24hviews"]) for row in day])
        if day else None,
        "total_snapshot_ratios": sorted(
            ratios, key=lambda row: (-row["reactions_per_view_pct"], int(row["id"]))
        ),
        "limitations": [
            "Total counters have mixed post ages and unknown measurement windows.",
            "Ratios describe the supplied snapshot, not comparable performance ranks.",
            "No 24h reactions: 24h engagement cannot be computed.",
            "Missing counters are unknown, never zero; no causal claims.",
        ],
    }


if __name__ == "__main__":
    print(json.dumps(summarize(read_corpus(CORPUS)), ensure_ascii=False, indent=2))
