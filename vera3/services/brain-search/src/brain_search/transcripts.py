"""Вырезка расшифровки для строк цитатного поиска, найденных только в ней.

Сначала маска всей расшифровки, потом выбор места вокруг найденной фразы.
"""
from __future__ import annotations

import asyncio
from typing import Any

from sqlalchemy import bindparam, text
from vera_shared.db.engine import get_session
from vera_shared.redact_cut import masked_position
from vera_shared.redact_view import redact_view

from brain_search.retrieval_select import Candidates
from brain_search.rows import Candidate

#: Знаков расшифровки по обе стороны найденного места.
TRANSCRIPT_AROUND = 200
#: Служебные знаки ts_headline вокруг совпавшей словоформы.
START_SEL, STOP_SEL = "\ue000", "\ue001"
#: Расшифровок за один запрос: они бывают в сотни тысяч знаков.
TRANSCRIPT_CHUNK = 4
_HEADLINE = "ts_headline('{cfg}', transcript_text, phraseto_tsquery('{cfg}', :phrase), :marks)"
# фрагмент нужен только при совпадении по словоформе: точную фразу найдёт Python
_TRANSCRIPTS = text(
    "SELECT id, transcript_text, CASE "
    "WHEN strpos(lower(transcript_text), lower(:phrase)) > 0 THEN NULL "
    "WHEN to_tsvector('russian', transcript_text) @@ phraseto_tsquery('russian', :phrase) "
    f"THEN {_HEADLINE.format(cfg='russian')} "
    f"ELSE {_HEADLINE.format(cfg='indonesian')} END AS fragment "
    "FROM events WHERE id IN :ids"
).bindparams(bindparam("ids", expanding=True))


def _match_position(raw: str, phrase: str, fragment: str | None) -> int:
    """Место фразы в расшифровке; для словоформы — первая метка внутри фрагмента ts_headline."""
    at = raw.lower().find(phrase.lower())
    mark = (fragment or "").find(START_SEL)
    if at >= 0 or mark < 0:
        return max(at, 0)
    plain = fragment.replace(START_SEL, "").replace(STOP_SEL, "")
    word = fragment[mark + 1:].split(STOP_SEL)[0]
    # ts_headline может заменить разметку в тексте: тогда ищем по более короткому куску
    for probe, offset in ((plain, mark), (plain[mark:mark + 40], 0), (word, 0)):
        if (start := raw.find(probe)) >= 0:
            return start + offset
    return 0


def _transcript_excerpt(row: Any, phrase: str) -> str:
    """Сначала маска всей расшифровки, потом выбор места: вырезать можно где угодно."""
    raw = row.transcript_text or ""
    masked = redact_view(raw)
    at = _match_position(raw, phrase, row.fragment)
    start = max(masked_position(raw, masked, at) - TRANSCRIPT_AROUND, 0)
    return "Transcript: " + masked[start:start + len(phrase) + 2 * TRANSCRIPT_AROUND]


async def fill_transcripts(found: Candidates, top: list[tuple[float, Candidate]],
                           phrase: str) -> list[tuple[float, Candidate]]:
    """Отдаваемым строкам цитатного поиска без текста — вырезка расшифровки."""
    ids = [c.id for _, c in top if c.content_text is None]
    texts: dict[int, str] = {}
    marks = f"MaxWords=80, MinWords=30, StartSel={START_SEL}, StopSel={STOP_SEL}"
    for i in range(0, len(ids), TRANSCRIPT_CHUNK):
        params = {"ids": ids[i:i + TRANSCRIPT_CHUNK], "phrase": phrase, "marks": marks}
        async with get_session() as s:
            rows = (await s.execute(_TRANSCRIPTS, params)).all()
        for row in rows:  # маска длинной расшифровки — сотни миллисекунд: не в цикле событий
            texts[row.id] = await asyncio.to_thread(_transcript_excerpt, row, phrase)

    def filled(c: Candidate) -> Candidate:
        return c._replace(content_text=texts[c.id]) if c.id in texts else c

    found.rows = [filled(c) for c in found.rows]
    return [(score, filled(c)) for score, c in top]
