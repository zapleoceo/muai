"""Маска ставится до вырезки: половина секрета на границе уже не узнаётся."""
import re
from collections import namedtuple

import pytest
from brain_search import retrieval
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.events import queries
from vera_shared.links import read
from vera_shared.redact_view import redact_view
from vera_shared.timeutil import utc_naive_now

TOKEN = "sk-" + "Zk9synthetic77" * 3
#: значение пароля без своей метки: метка остаётся по другую сторону вырезки
SECRET = "Zk9synthetic77" * 2
PHRASE = "встречаемся в пятницу"
pytestmark = pytest.mark.asyncio
Row = namedtuple("Row", "id source source_event_id occurred_at content_text importance embedding rank account is_excerpt")


@pytest.mark.parametrize("limit, preview", [
    (queries.PREVIEW_CHARS, lambda row: queries.event_preview(row)["content_preview"]),
    (read.PREVIEW_CHARS, lambda row: read._preview({
        "id": 1, "source": "gmail", "account": None, "occurred_at": row.occurred_at, "chat": None,
        "content_text": row.content_text, "importance": None, "project": None})["content_preview"]),
])
async def test_previews_are_cut_after_masking(sqlite_db, limit, preview):
    row = EventRow(id=1, source="gmail", source_event_id="1", occurred_at=utc_naive_now(),
                   content_text="z" * (limit - 10) + " " + TOKEN)
    async with get_session() as s:
        s.add(row)
    assert "sk-Zk9" not in preview(row)


class _Transcripts:
    """Вместо Postgres: вырезает из расшифровки по числам из самого SQL."""

    def __init__(self, transcript: str) -> None:
        self.transcript = transcript

    async def execute(self, stmt, params):
        before, length = map(int, re.search(
            r"- (\d+), 1\) FOR char_length\(:phrase\) \+ (\d+)", str(stmt)).groups())
        start = max(self.transcript.find(PHRASE) - before, 0)
        excerpt = self.transcript[start:start + len(PHRASE) + length]
        rows = [Row(1, "telegram", "1", utc_naive_now(), "Transcript: " + excerpt, None, None, 1.0, None, True)]
        return type("Result", (), {"all": lambda _self: rows})()


async def test_transcript_excerpt_is_cut_after_masking():
    # метка на 10 знаков раньше прежнего начала вырезки, значение — внутри неё
    tail = "y" * (retrieval.TRANSCRIPT_AROUND - len(SECRET) - 1)
    transcript = "x " * 600 + "password: " + SECRET + " " + tail + PHRASE + " z" * 600
    [found] = await retrieval._phrase_rows(_Transcripts(transcript), PHRASE, None, None)
    assert PHRASE in found.content_text
    assert SECRET not in redact_view(found.content_text)
    assert len(found.content_text) <= len("Transcript: ") + 2 * retrieval.TRANSCRIPT_AROUND + len(PHRASE)


async def test_full_text_hit_is_left_whole():
    row = Row(1, "gmail", "1", utc_naive_now(), "Transcript: " + "x" * 2000, None, None, 1.0, None, False)
    assert retrieval._clip_transcript(row, PHRASE).content_text == row.content_text


def _clipped(transcript: str) -> str:
    return retrieval._phrase_rows(_Transcripts(transcript), PHRASE, None, None)


@pytest.mark.parametrize("before", [0, 50, 200, 900, 5000])
async def test_clean_excerpt_keeps_the_former_edges(before):
    transcript = ("слово " * 1000)[:before] + PHRASE + " дальше" * 1000
    [found] = await _clipped(transcript)
    start = max(before - 200, 0)
    assert found.content_text == "Transcript: " + transcript[start:start + len(PHRASE) + 400]


#: 1688 знаков: длиннее прежнего запаса
JWT = "eyJ" + "a1B2" * 140 + ".eyJ" + "c3D4" * 140 + "." + "Zk9synthetic77" * 39


@pytest.mark.parametrize("transcript", [
    "x " * 2000 + JWT + " " + PHRASE + " z" * 2000,
    "x " * 2000 + PHRASE + " " + JWT + " z" * 2000,
    "x " * 2000 + JWT * 3 + PHRASE + JWT * 3 + " z" * 2000,
], ids=["left", "right", "glued"])
async def test_long_token_next_to_the_phrase_stays_hidden(transcript):
    [found] = await _clipped(transcript)
    assert PHRASE in found.content_text
    assert "Zk9synthetic" not in found.content_text and "a1B2a1B2" not in found.content_text
    assert "c3D4c3D4" not in found.content_text


async def test_word_form_hit_keeps_at_most_eighty_words():
    text = "Transcript: " + "[00:12] " + "до " * 100 + retrieval.START_SEL + "встречу" + retrieval.STOP_SEL + " password: " + SECRET + " после" * 100
    row = Row(1, "telegram", "1", utc_naive_now(), text, None, None, 1.0, None, True)
    found = retrieval._clip_transcript(row, PHRASE).content_text.removeprefix("Transcript: ")
    assert " встречу " in found and SECRET not in found and retrieval.START_SEL not in found
    assert len(found.split()) <= 80


async def test_masked_phrase_still_gives_the_context_around_it():
    transcript = "x " * 2000 + "рядом password: " + PHRASE + " дальше" + " z" * 2000
    [found] = await _clipped(transcript)
    assert "рядом password:" in found.content_text and "в пятницу дальше" in found.content_text


async def test_masked_phrase_does_not_expose_the_margin_edge():
    # левый край запаса — между меткой и значением, фразу закрывает маска
    margin = retrieval.TRANSCRIPT_AROUND + retrieval.TRANSCRIPT_SPARE
    value, label = " " + SECRET + " ", "password: "
    filler = ("y " * margin)[:margin - len(value) - len(label) - 1] + " "
    transcript = "x " * 2000 + "password:" + value + filler + label + PHRASE + " z" * 2000
    assert transcript[transcript.find(PHRASE) - margin:].startswith(value)
    [found] = await _clipped(transcript)
    assert SECRET not in found.content_text


async def test_bracketed_label_in_word_form_hit_is_masked():
    text = "Transcript: " + retrieval.START_SEL + "password" + retrieval.STOP_SEL + ": " + SECRET
    row = Row(1, "telegram", "1", utc_naive_now(), text, None, None, 1.0, None, True)
    assert SECRET not in retrieval._clip_transcript(row, PHRASE).content_text
