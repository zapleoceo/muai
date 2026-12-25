"""Fetch bounded search candidates from events.

The primary path includes recent events before their embeddings exist. FTS,
project and time scopes use a left join for optional vector similarity; the
unscoped vector path also keeps unembedded recent rows. ANN adds older semantic
matches; it runs concurrently with the primary query, each in its own session
(prod 08.12.2026: the two legs were 1-8 s each, run back to back). Search does
not mutate stored events.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.exc import DBAPIError
from vera_shared.db import vectors
from vera_shared.db.engine import get_session
from vera_shared.db.vectors import as_pg_vector
from vera_shared.redact_view import MASK, redact_view

from brain_search.accounts import fetch_matching_accounts
from brain_search.ann import merge_candidates, vec_sim_column
from brain_search.budget import (
    DEFAULT,
    STATEMENT_TIMEOUT_SQL,
    SearchBudget,
    is_canceled,
)
from brain_search.fts import fts_match_sql, fts_phrase_match_sql, fts_rank_sql
from brain_search.identifier_rows import (
    IDENTIFIER_RANK,
    fetch_identifier_rows,
    merge_identifier_rows,
)
from brain_search.retrieval_filters import (
    NOT_A_WORLD_EVENT,
    LinkScope,
    account_clause,
    is_scoped,
    links_clause,
    project_clause,
    semantic_filter,
    source_clause,
)
from brain_search.rows import META_COLUMNS, Candidate
from brain_search.semantic import fetch_semantic
from brain_search.title_rows import fetch_title_rows, merge_title_rows

__all__ = ["CANDIDATE_POOL", "RECENT_FALLBACK", "Candidates", "LinkScope", "account_clause",
           "fetch_candidates", "fill_transcripts", "project_clause", "semantic_filter"]

log = logging.getLogger(__name__)

#: Ширина выборки до скоринга. Скоринг переупорядочивает по косинусу и
#: весу источника, поэтому забираем заметно больше, чем отдадим.
CANDIDATE_POOL = 200
#: Ветка «ни слов, ни времени, ни вектора» — показать просто свежее.
RECENT_FALLBACK = 30

_BASE_COLUMNS = ("id, source, source_event_id, occurred_at, "
                 "{content_expr} AS content_text, importance")
_PLAIN = "0.0 AS rank, account"


@dataclass
class Candidates:
    """Строки + пояснение, какой веткой они получены (для логов и тестов)."""
    rows: list[Any]
    mode: str
    acc_words: list[str] = field(default_factory=list)
    title_found: bool = False


def _select(*, extra_cols: str, join: str, where: str, order: str,
            limit_sql: str, with_vec: bool = False,
            content_expr: str = "content_text", fenced: bool = False) -> Any:
    # первые девять колонок — по позициям (rows.Candidate), остальные по именам;
    # седьмая (embedding) зарезервирована и всегда NULL: вектор не покидает БД
    sim = vec_sim_column() if with_vec else ""
    join_sql = f"{join} event_embeddings ee ON ee.event_id = events.id" if with_vec else ""
    source, where_sql = "events", f"WHERE {where}"
    if fenced:
        # ранг считается только по строкам, прошедшим фильтр (см. `_fenced_rank`)
        source, where_sql = f"(SELECT * FROM events WHERE {where} OFFSET 0) events", ""
    return text(f"""
        SELECT {_BASE_COLUMNS.format(content_expr=content_expr)}, NULL AS embedding,
               {extra_cols}{sim}, {META_COLUMNS}
        FROM {source}
        {join_sql}
        {where_sql}
        ORDER BY {order}
        LIMIT {limit_sql}
    """)


async def _primary_within(s, *, fts_timeout_ms: int | None = None,
                          **kw) -> tuple[Candidates, bool]:
    """Полнотекст под потолком бюджета; не уложился — та же выборка без слов."""
    if not (fts_timeout_ms and kw["ts_query"]):
        return await _primary_with_degrade(s, **kw)
    try:
        async with s.begin_nested():
            await s.execute(STATEMENT_TIMEOUT_SQL, {"timeout": str(fts_timeout_ms)})
            return await _primary_with_degrade(s, **kw)
    except DBAPIError as e:
        if not is_canceled(e):
            raise
        log.warning("retrieval: полнотекст не уложился в %d мс — выборка без слов",
                    fts_timeout_ms)
    return await _primary_with_degrade(s, **{**kw, "ts_query": ""})


async def _primary_with_degrade(s, **kw) -> tuple[Candidates, bool]:
    """(кандидаты, считался ли косинус в БД). Пока event_embeddings держит
    ACCESS EXCLUSIVE (VACUUM FULL из runbook), JOIN по ней ждёт блокировку;
    lock_timeout обрывает ожидание, и поиск идёт без вектора — на одном
    полнотексте, а не висит минутами."""
    if kw["q_vec"] is None:
        return await _primary(s, with_vec=False, **kw), False
    try:
        async with s.begin_nested():
            await s.execute(vectors.LOCK_TIMEOUT_SQL, vectors.lock_timeout_params())
            return await _primary(s, with_vec=True, **kw), True
    except DBAPIError as e:
        if is_canceled(e):
            raise
        log.warning("retrieval: event_embeddings недоступна (%s) — поиск без вектора",
                    type(e.orig).__name__ if e.orig is not None else type(e).__name__)
    return await _primary(s, with_vec=False, **kw), False


async def fetch_candidates(
    *, ts_query: str, acc_words: list[str], time_range, project,
    q_vec: list[float] | None, limit: int, source: str | None = None,
    links: LinkScope | None = None,
    exact_event_ids: list[int] | None = None,
    tickets: list[str] | None = None,
    title: str | None = None,
    phrase: str | None = None,
    budget: SearchBudget = DEFAULT,
) -> Candidates:
    """Кандидаты для скоринга: основной режим + смысловые из ANN. Частые слова из `ts_query`
    уже убраны (`frequent_terms`): это делает вызывающий, один раз для всех своих выборок."""
    if exact_event_ids or phrase:
        async with get_session() as s:
            if exact_event_ids:
                rows = await _exact_rows(s, exact_event_ids[:limit], source, links,
                                         time_range=time_range, project=project)
                return Candidates([Candidate.of(row) for row in rows], "exact_id")
            rows = await _phrase_rows(s, phrase, source, links,
                                      time_range=time_range, project=project)
            return Candidates([Candidate.of(row) for row in rows], "phrase")
    found = await _primary_and_semantic(
        budget, q_vec, ts_query=ts_query, acc_words=acc_words, time_range=time_range,
        project=project, limit=limit, source=source, links=links)
    if tickets or (title and time_range):
        async with get_session() as s:
            if tickets:
                exact = await fetch_identifier_rows(
                    s, tickets, source=source, links=links,
                    time_range=time_range, project=project)
                found.rows = merge_identifier_rows(found.rows, exact)
                found.mode += "+ticket"
            if title and time_range:
                exact_titles = await fetch_title_rows(
                    s, title, source=source, links=links,
                    time_range=time_range, project=project)
                found.rows = merge_title_rows(found.rows, exact_titles)
                found.title_found = bool(exact_titles)
                found.mode += "+title"
    found.rows = [Candidate.of(r) for r in found.rows]
    return found


async def _primary_leg(budget: SearchBudget, **kw) -> tuple[Candidates, bool]:
    async with get_session() as s:
        return await _primary_within(s, fts_timeout_ms=budget.fts_timeout_ms, **kw)


async def _primary_and_semantic(budget: SearchBudget, q_vec: list[float] | None,
                                **kw) -> Candidates:
    """Основная выборка и ANN параллельно. Если основная ушла без вектора
    (event_embeddings под блокировкой), смысловые строки отбрасываются —
    как раньше, когда ANN в этом случае не запускался вовсе."""
    if q_vec is None:
        found, _ = await _primary_leg(budget, q_vec=None, **kw)
        return found
    where, params = semantic_filter(kw["project"], kw["time_range"], kw["source"], kw["links"])
    (found, with_vec), semantic = await asyncio.gather(
        _primary_leg(budget, q_vec=q_vec, **kw),
        fetch_semantic(q_vec, where, params, timeout_ms=budget.ann_timeout_ms,
                       scoped_k=budget.ann_scoped_k,
                       scoped=is_scoped(kw["project"], kw["time_range"],
                                        kw["source"], kw["links"])))
    if with_vec:
        before = len(found.rows)
        found.rows = merge_candidates(found.rows, semantic)
        log.info("retrieval=%s+ann: %d → %d", found.mode, before, len(found.rows))
    return found


async def _exact_rows(s, event_ids: list[int], source: str | None,
                      links: LinkScope | None, *, time_range=None, project=None) -> list[Any]:
    """Read named legacy events independently of FTS and embedding freshness."""
    scope_sql, scope_params = semantic_filter(project, time_range, source, links)
    binds = {f"event_id_{i}": event_id for i, event_id in enumerate(event_ids)}
    placeholders = ",".join(f":event_id_{i}" for i in range(len(event_ids)))
    stmt = _select(
        extra_cols="1000.0 AS rank, account", join="LEFT JOIN",
        where=f"events.id IN ({placeholders}) AND ({scope_sql})",
        order="events.id", limit_sql=str(len(event_ids)),
    )
    rows = list((await s.execute(stmt, binds | scope_params)).all())
    by_id = {Candidate.of(row).id: row for row in rows}
    return [by_id[event_id] for event_id in event_ids if event_id in by_id]


async def _phrase_rows(s, phrase: str, source: str | None,
                       links: LinkScope | None, *, time_range=None, project=None) -> list[Any]:
    """Return contiguous quoted matches within the same access and scope filters."""
    scope_sql, scope_params = semantic_filter(project, time_range, source, links)
    content_match = " OR ".join(
        f"to_tsvector('{cfg}', content_text) @@ phraseto_tsquery('{cfg}', :phrase)"
        for cfg in ("russian", "indonesian")
    )
    # расшифровку в кандидаты не берём: вырезку отдаваемым строкам делает fill_transcripts
    content_expr = f"CASE WHEN ({content_match}) THEN content_text END"
    stmt = _select(
        extra_cols=f"{IDENTIFIER_RANK} AS rank, account", join="LEFT JOIN",
        where=f"({scope_sql}) AND {fts_phrase_match_sql('phrase')}",
        order="occurred_at DESC", limit_sql=str(CANDIDATE_POOL),
        content_expr=content_expr,
    )
    return list((await s.execute(stmt, {**scope_params, "phrase": phrase})).all())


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


def _masked_position(raw: str, masked: str, at: int) -> int:
    """Где в замаскированном тексте место raw[at]; закрытое маской — сама маска."""
    end = shift = 0
    for i, piece in enumerate(masked.split(MASK)):
        start = raw.find(piece, end) if i else 0
        if at < start:
            return max(shift - len(MASK), 0)
        if at < start + len(piece):
            return shift + at - start
        end, shift = start + len(piece), shift + len(piece) + len(MASK)
    return max(len(masked) - 1, 0)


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
    start = max(_masked_position(raw, masked, at) - TRANSCRIPT_AROUND, 0)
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


def _fenced_rank(link_sql: str) -> bool:
    """Огородить ли ранг полнотекста за фильтром людей. ts_rank пересчитывает
    to_tsvector на каждом совпадении — это и есть цена полнотекста (прод
    08.12.2026: «жил:*» — 22 тыс. строк, матч 0.2 с, ранг 1.8 с). Планировщик
    считал ранг до EXISTS и сортировал все совпадения; с оградой (OFFSET 0) под
    author_ids=[18] ранжируется 1.3 тыс. из 22 тыс., 2.7 → 0.4 с, выдача та же.
    Без фильтра людей ограда вредна: терялся параллельный план, 2 → 10 с."""
    return bool(link_sql)


async def _run(s, stmt, params: dict[str, Any], mode: str,
               acc_words: list[str] | None = None) -> Candidates:
    rows = list((await s.execute(stmt, params)).all())
    log.info("retrieval=%s: %d", mode, len(rows))
    return Candidates(rows, mode, acc_words or [])


async def _project_rows(s, *, ts_query: str, project, time_range, source,
                        vec_params: dict[str, Any], with_vec: bool,
                        limit: int, links: LinkScope | None = None) -> Candidates:
    """Слова запроса работают внутри проекта: FTS-ранг и ANN-добавка. Только
    когда содержательных слов нет (или они ничего не нашли) — свежее."""
    where, params = project_clause(project, time_range, source, links)
    if ts_query:
        stmt = _select(extra_cols=f"{fts_rank_sql()} AS rank, account",
                       join="LEFT JOIN", where=f"{where} AND {fts_match_sql()}",
                       order="rank DESC, occurred_at DESC",
                       limit_sql=str(CANDIDATE_POOL), with_vec=with_vec,
                       fenced=_fenced_rank(links_clause(links)[0]))
        found = await _run(s, stmt, {**params, **vec_params, "tsq": ts_query},
                           f"project({project.name})+fts")
        if found.rows:
            return found
    stmt = _select(extra_cols=_PLAIN, join="LEFT JOIN", where=where,
                   order="occurred_at DESC", limit_sql=":lim", with_vec=with_vec)
    return await _run(s, stmt, {**params, **vec_params, "lim": max(limit, RECENT_FALLBACK)},
                      f"project({project.name})+recent")


async def _primary(s, *, ts_query: str, acc_words: list[str], time_range,
                   project, q_vec: list[float] | None, with_vec: bool,
                   limit: int, source: str | None = None,
                   links: LinkScope | None = None) -> Candidates:
    """Режимы перечислены в порядке убывания точности."""
    vec_params: dict[str, Any] = {}
    if with_vec and q_vec is not None:
        vec_params = {"q": as_pg_vector(q_vec)}
    time_where = ""
    time_params: dict[str, Any] = {}
    if time_range:
        time_where = " AND occurred_at >= :t_start AND occurred_at < :t_end"
        time_params = {"t_start": time_range[0], "t_end": time_range[1]}
    src_sql, src_params = source_clause(source)
    link_sql, link_params = links_clause(links)
    src_sql, src_params = src_sql + link_sql, {**src_params, **link_params}
    world = NOT_A_WORLD_EVENT + src_sql

    if project is not None:
        return await _project_rows(s, ts_query=ts_query, project=project,
                                   time_range=time_range, source=source,
                                   vec_params=vec_params, with_vec=with_vec,
                                   limit=limit, links=links)

    if ts_query:
        acc_where, acc_match, acc_params = account_clause(
            await fetch_matching_accounts(s, acc_words))
        stmt = _select(
            extra_cols=f"{fts_rank_sql()} AS rank, account, {acc_match} AS acc_match",
            join="LEFT JOIN",
            where=f"({fts_match_sql()}{acc_where}){time_where}{world}",
            # acc_match первым: иначе account-совпадения с rank=0 (англ.
            # письма) отрезаются лимитом в пользу FTS-матчей.
            order="acc_match DESC, rank DESC, occurred_at DESC",
            limit_sql=str(CANDIDATE_POOL), with_vec=with_vec,
            fenced=_fenced_rank(link_sql),
        )
        found = await _run(s, stmt, {"tsq": ts_query, **acc_params, **time_params,
                                     **src_params, **vec_params}, "fts", acc_words)
        if found.rows or not time_range:
            return found
        # FTS ничего не дал, но окно задано — отдадим всё окно

    if time_range:
        stmt = _select(extra_cols=_PLAIN, join="LEFT JOIN",
                       where=f"1=1{time_where}{world}", order="occurred_at DESC",
                       limit_sql=str(CANDIDATE_POOL), with_vec=with_vec)
        return await _run(s, stmt, {**time_params, **src_params, **vec_params}, "time")

    if q_vec is not None:
        # Newly received events can be searched before embedding finishes.
        # Keep them in the recent pool; ANN still adds older semantic matches.
        stmt = _select(extra_cols=_PLAIN, join="LEFT JOIN", where=f"1=1{world}",
                       order="occurred_at DESC", limit_sql=str(CANDIDATE_POOL),
                       with_vec=with_vec)
        return await _run(s, stmt, {**src_params, **vec_params}, "vector+recent")

    stmt = _select(extra_cols=_PLAIN, join="LEFT JOIN", where=f"1=1{world}",
                   order="occurred_at DESC", limit_sql=str(RECENT_FALLBACK))
    return await _run(s, stmt, src_params, "recent")
