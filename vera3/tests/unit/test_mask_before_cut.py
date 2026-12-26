"""Маска ставится до вырезки: половина секрета на границе уже не узнаётся."""
from types import SimpleNamespace

import pytest
from brain_search import transcripts
from brain_search.retrieval_select import Candidates
from brain_search.rows import Candidate
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.events import queries
from vera_shared.links import read
from vera_shared.timeutil import utc_naive_now

TOKEN = "sk-" + "Zk9synthetic77" * 3
#: значение пароля без своей метки: метка остаётся по другую сторону вырезки
SECRET = "Zk9synthetic77" * 2
PHRASE = "встречаемся в пятницу"


@pytest.mark.asyncio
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


def _excerpt(transcript: str, fragment: str | None = None) -> str:
    row = SimpleNamespace(transcript_text=transcript, fragment=fragment)
    return transcripts._transcript_excerpt(row, PHRASE).removeprefix("Transcript: ")


@pytest.mark.parametrize("before", [0, 50, 200, 900, 5000])
def test_clean_excerpt_keeps_the_former_edges(before):
    transcript = ("слово " * 1000)[:before] + PHRASE + " дальше" * 1000
    start = max(before - 200, 0)
    assert _excerpt(transcript) == transcript[start:start + len(PHRASE) + 400]


JWT = "eyJ" + "a1B2" * 140 + ".eyJ" + "c3D4" * 140 + "." + "Zk9synthetic77" * 39


@pytest.mark.parametrize("transcript", [
    "x " * 2000 + "password: " + SECRET + " " + JWT + " " + PHRASE + " z" * 2000,
    "x " * 2000 + PHRASE + " " + JWT + " password: " + SECRET + " z" * 2000,
    "x " * 2000 + "password: " + PHRASE + " " + SECRET + " z" * 2000,
], ids=["before", "after", "phrase-masked"])
def test_excerpt_is_taken_from_the_masked_text(transcript):
    found = _excerpt(transcript)
    assert "[скрыто]" in found
    assert "Zk9synthetic" not in found.replace(SECRET + " z", "") and "a1B2a1B2" not in found
    if "password: " + PHRASE not in transcript:
        assert PHRASE in found and SECRET not in found


def test_word_form_inside_a_secret_shows_the_mask_and_its_surroundings():
    transcript = "x " * 2000 + "ключ password: встречу-" + SECRET + " отправили" + " z" * 2000
    marked = transcript.replace("встречу", transcripts.START_SEL + "встречу" + transcripts.STOP_SEL)
    marked = marked[marked.index(transcripts.START_SEL) - 20:][:80]
    found = _excerpt(transcript, marked)
    assert "password: [скрыто] отправили" in found and SECRET not in found


def test_position_follows_text_shortened_by_masks():
    transcript = ("password: " + SECRET + " ") * 200 + "рядом встречу сейчас" + " z" * 2000
    fragment = "рядом " + transcripts.START_SEL + "встречу" + transcripts.STOP_SEL + " сейчас"
    assert "рядом встречу сейчас" in _excerpt(transcript, fragment)


@pytest.mark.parametrize("tail", ["позвонили клиенту", "<br> позвонили клиенту"], ids=["plain", "markup"])
def test_the_fragment_wins_over_an_earlier_query_word(tail):
    transcript = "Менеджер пришёл. " + "слово " * 300 + "менеджеры " + tail
    word = transcripts.START_SEL + "менеджеры" + transcripts.STOP_SEL
    fragment = "слово слово " + word + " " + tail.replace("<br>", "")
    assert "менеджеры" in _excerpt(transcript, fragment) and "пришёл" not in _excerpt(transcript, fragment)


@pytest.mark.asyncio
async def test_only_rows_without_text_get_an_excerpt(monkeypatch):
    asked = []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def execute(self, _stmt, params):
            asked.append(params["ids"])
            rows = [SimpleNamespace(id=1, transcript_text="да " + PHRASE, fragment=None)]
            return SimpleNamespace(all=lambda: rows)

    monkeypatch.setattr(transcripts, "get_session", Session)
    now = utc_naive_now()
    rows = [Candidate(1, "telegram", "1", now, None, None, None, 1.0, None),
            Candidate(2, "gmail", "2", now, "письмо", None, None, 1.0, None),
            Candidate(3, "telegram", "3", now, None, None, None, 1.0, None)]
    found = Candidates(rows, "phrase")
    top = await transcripts.fill_transcripts(found, [(1.0, rows[0]), (0.5, rows[1])], PHRASE)
    assert asked == [[1]]
    assert [c.content_text for _, c in top] == ["Transcript: да " + PHRASE, "письмо"]
    assert [c.content_text for c in found.rows] == ["Transcript: да " + PHRASE, "письмо", None]
