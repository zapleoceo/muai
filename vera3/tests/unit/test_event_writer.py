"""Общий писатель событий `vera_shared.ingest.writer` на SQLite.

Шесть входов — общим набором `tests/event_writer_cases.py` (тот же набор
идёт на Postgres в `integration/test_event_writer_pg.py`); правило строки —
здесь, без базы.
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

import pytest
from vera_shared.ingest import START_STATUSES, clean_text, event_values, insert_events
from vera_shared.text_chunks import MAX_CONTENT_CHARS, MAX_TRANSCRIPT_CHARS

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from event_writer_cases import CASES  # noqa: E402

AT = datetime(2026, 12, 26, 10, 0)


def _spec(**over) -> dict:
    return {"source": "slack", "source_event_id": "C1:1", "occurred_at": AT, **over}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(CASES.values()), ids=list(CASES))
async def test_every_entry_point_writes_clean_and_once(sqlite_db, case):
    await case()


class TestEmptyText:
    @pytest.mark.parametrize("value", [None, "", "   ", "\n\t", "\x00", " \x00 "])
    def test_no_text_is_an_empty_string(self, value):
        assert clean_text(value) == ""

    def test_missing_text_is_written_as_empty(self):
        assert event_values(_spec())["content_text"] == ""

    def test_real_text_keeps_its_edges(self):
        assert clean_text("  привет\n") == "  привет\n"


class TestLength:
    def test_content_is_clipped_to_the_ceiling(self):
        row = event_values(_spec(content_text="я" * (MAX_CONTENT_CHARS + 10)))
        assert len(row["content_text"]) == MAX_CONTENT_CHARS

    def test_transcript_has_its_own_ceiling(self):
        row = event_values(_spec(transcript_text="я" * (MAX_TRANSCRIPT_CHARS + 10)))
        assert len(row["transcript_text"]) == MAX_TRANSCRIPT_CHARS

    def test_short_columns_are_clipped_to_the_model(self):
        row = event_values(_spec(account="a" * 300, category="c" * 80))
        assert (len(row["account"]), len(row["category"])) == (255, 50)

    def test_dedup_key_is_never_clipped(self):
        """Обрезанный ключ склеил бы два разных события в одно."""
        key = "k" * 300
        assert event_values(_spec(source_event_id=key))["source_event_id"] == key


class TestNul:
    def test_every_text_field_and_json_key_is_cleaned(self):
        row = event_values(_spec(
            source_event_id="C1:\x001", account="a\x00", category="c\x00",
            content_text="текст\x00", transcript_text="слова\x00",
            metadata_={"k\x00": ["v\x00"]}, content_extra={"x": "y\x00"},
            entity_hints=[{"identifier": "i\x00"}], triage_metadata={"m": "\x00"}))
        assert row["source_event_id"] == "C1:1"
        assert (row["account"], row["category"]) == ("a", "c")
        assert (row["content_text"], row["transcript_text"]) == ("текст", "слова")
        assert row["metadata_"] == {"k": ["v"]}
        assert row["content_extra"] == {"x": "y"}
        assert row["entity_hints"] == [{"identifier": "i"}]
        assert row["triage_metadata"] == {"m": ""}


class TestStartStatus:
    def test_default_is_pending(self):
        assert event_values(_spec())["triage_status"] == "pending"

    @pytest.mark.parametrize("status", START_STATUSES)
    def test_known_start_statuses_are_kept(self, status):
        assert event_values(_spec(triage_status=status))["triage_status"] == status

    def test_normal_starts_are_listed(self):
        assert {"pending", "media_pending"} <= set(START_STATUSES)

    @pytest.mark.parametrize("status", ["bogus", "Done", "pending "])
    def test_unknown_statuses_are_refused(self, status):
        """Опечатка в статусе — событие, которое не подберёт ни один воркер."""
        with pytest.raises(ValueError):
            event_values(_spec(triage_status=status))

    @pytest.mark.asyncio
    async def test_batch_drops_a_bad_status_instead_of_failing(self, sqlite_db):
        fresh = await insert_events([_spec(source_event_id="ok"),
                                     _spec(source_event_id="bad", triage_status="bogus")])
        assert [row["source_event_id"] for row in fresh] == ["ok"]


class TestShape:
    def test_unknown_field_is_refused(self):
        """`metadata` вместо `metadata_` молча ушёл бы мимо колонки."""
        with pytest.raises(ValueError):
            event_values(_spec(metadata={"a": 1}))

    @pytest.mark.parametrize("missing", ["source", "source_event_id", "occurred_at"])
    def test_required_fields(self, missing):
        spec = _spec()
        spec.pop(missing)
        with pytest.raises(ValueError):
            event_values(spec)
