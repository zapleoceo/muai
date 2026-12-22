"""Человек из вопроса: распознавание имени и подъём его событий."""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from brain_search import person_scope, person_search, search_service
from brain_search.budget import DEFAULT, LIVE
from brain_search.context.deadline import Deadline
from brain_search.identifier_rows import IDENTIFIER_RANK
from brain_search.models import SearchQuery
from brain_search.person_names import name_pattern, name_tokens
from brain_search.retrieval import Candidates
from brain_search.rows import Candidate
from brain_search.scoring import score_candidates
from sqlalchemy.exc import OperationalError
from vera_shared.db import vectors
from vera_shared.graph.repo import PersonNamesRow

NOW = datetime(2026, 12, 12, 12)


def _cand(event_id: int, days_ago: int, rank: float = 0.0) -> Candidate:
    return Candidate(event_id, "telegram", str(event_id), NOW - timedelta(days=days_ago),
                     "text", None, None, rank, None)


def _finds(word: str, name: str) -> bool:
    return bool(re.search(rf"(?<!\w){name_pattern(word)}(?!\w)", name, re.IGNORECASE))


def test_name_tokens_skip_the_first_word_and_short_words():
    assert name_tokens("Последний разговор с Ольгой Крячко") == ["Ольгой", "Крячко"]
    assert name_tokens("последние сообщения от Ли Визардиум") == ["Визардиум"]
    assert name_tokens("Hetzner invoice") == []


def test_one_name_in_two_cases_is_one_token():
    assert name_tokens("что Ольга ответила Ольге") == ["Ольга"]


@pytest.mark.parametrize(("word", "name"), [
    ("Ольгой", "Ольга"), ("Вадимом", "Вадим"), ("Сергеем", "Сергей"), ("Игорем", "Игорь"),
    ("Павлом", "Павел"), ("Марией", "Мария"), ("Дмитрию", "Дмитрий"), ("Любовью", "Любовь"),
    ("Кудрявцевой", "Кудрявцева"), ("Кудрявцевым", "Кудрявцев"), ("Корчевского", "Корчевский"),
    ("Толстым", "Толстой"), ("Кравцом", "Кравец"), ("Шевченко", "Шевченко"),
    # короткие имена
    ("Оля", "Оля"), ("Оли", "Оля"), ("Олей", "Оля"), ("Анной", "Анна"), ("Анне", "Анна"),
    ("Юлией", "Юлия"), ("Юлии", "Юлия"), ("Юлю", "Юля"),
    # «ё» с любой стороны
    ("Петром", "Пётр"), ("Пётр", "Петр"), ("Алёной", "Алена"), ("Соловьёвым", "Соловьев"),
    ("Соловьевым", "Соловьёв"),
    # латиница и украинская запись
    ("Кудрявцевым", "Kudryavtsev"), ("Нерозя", "Nerozya"), ("Марией", "Maria"),
    ("Дмитрием", "Dmitry"), ("Александром", "Alexandr"), ("Викторией", "Victoria"),
    ("Сергеем", "Сергій"), ("Сергеем", "Serhii"), ("Корчевским", "Корчевський"),
    ("Юлией", "Julia"),
])
def test_case_forms_find_the_name(word, name):
    assert _finds(word, name)


@pytest.mark.parametrize("forms", [
    "Дмитрий Дмитрия Дмитрию Дмитрием Дмитрии", "Юрий Юрия Юрию Юрием Юрии",
    "Евгений Евгения Евгению Евгением Евгении", "Сергей Сергея Сергею Сергеем Сергее",
    "Андрей Андрея Андрею Андреем Андрее", "Николай Николая Николаю Николаем Николае",
    "Александр Александра Александру Александром Александре",
    "Александра Александры Александре Александру Александрой",
    "Евгения Евгении Евгению Евгенией", "Валентин Валентина Валентину Валентином Валентине",
    "Валентина Валентины Валентине Валентину Валентиной",
    "Павел Павла Павлу Павлом Павле", "Лев Льва Льву Львом Льве", "Илья Ильи Илье Илью Ильёй",
    "Игорь Игоря Игорю Игорем Игоре", "Наталья Натальи Наталье Наталью Натальей",
    "Петров Петрова Петрову Петровым Петрове", "Петрова Петровой Петрову",
    "Корчевский Корчевского Корчевскому Корчевским Корчевском", "Корчевская Корчевской Корчевскую",
    "Коломоец Коломойца Коломойцу Коломойцем", "Соловей Соловья Соловью Соловьём Соловье",
    "Сергій Сергія Сергію Сергієм Сергієві", "Дмитро Дмитра Дмитру Дмитром Дмитрові",
])
def test_every_case_leads_to_the_nominative(forms):
    name, *cases = forms.split()
    assert [word for word in cases if not _finds(word, name)] == []


@pytest.mark.parametrize(("word", "name"), [
    ("Слава", "Slack"), ("Slack", "Слава"), ("Slack", "Slava"), ("Мария", "Марк"),
    ("Мария", "Марина"), ("Марией", "Марк"), ("Марк", "Мария"), ("Оля", "Олег"),
    ("Олей", "Олег"), ("Олегом", "Оля"), ("Ольгу", "Олег"), ("Максима", "Макс"), ("Анна", "Анненков"), ("Анной", "Анненкова"),
    ("Юлия", "Юлиан"), ("Юлией", "Юлиан"), ("Иван", "Иванов"), ("Кудрявцевым", "Кудряшов"),
])
def test_other_names_are_not_found(word, name):
    assert not _finds(word, name)


def test_focus_lifts_the_persons_events_and_keeps_freshness_to_them():
    fresh_other, old_person, new_person = _cand(1, 1, rank=0.3), _cand(2, 200), _cand(3, 5)
    ranked = [c.id for _, c in score_candidates(
        [fresh_other, old_person, new_person], None, [], recency=0.5, now=NOW,
        focus=frozenset({2, 3}))]
    assert ranked == [3, 2, 1]


def test_without_focus_ranking_is_unchanged():
    rows = [_cand(1, 1, rank=0.3), _cand(2, 200)]
    plain = [c.id for _, c in score_candidates(rows, None, [], recency=0.5, now=NOW)]
    assert plain == [1, 2]


class _Session:
    """Сессия без базы: считает запросы и отдаёт активность людей."""

    def __init__(self, activity: dict[int, int] | None = None, error: Exception | None = None):
        self.bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
        self.activity, self.error, self.statements = activity or {}, error, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, stmt, params=None):
        self.statements.append(str(stmt))
        if self.error:
            raise self.error
        rows = list(self.activity.items())
        return SimpleNamespace(tuples=lambda: SimpleNamespace(all=lambda: rows))


async def _resolve(monkeypatch, question: str, people: list[PersonNamesRow],
                   rejected: set[tuple[int, int]] = frozenset()) -> list[int]:
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "18")
    monkeypatch.setattr(person_scope, "find_people_by_name_pattern",
                        AsyncMock(return_value=people))
    monkeypatch.setattr(person_scope, "rejected_pairs", AsyncMock(return_value=rejected))
    session = _Session({p.entity_id: 10 + p.entity_id for p in people})
    return await person_scope.resolve_people(session, question, Deadline(1000))


def _person(eid: int, *names: str, tg: str | None = None) -> PersonNamesRow:
    return PersonNamesRow(eid, names, telegram_ids=frozenset({f"user:{tg}"} if tg else ()))


@pytest.mark.asyncio
@pytest.mark.parametrize(("question", "people", "expected"), [
    # один человек в нескольких сущностях: транслит, уменьшительное, лишнее слово
    ("что писал Вадим Ветров", [_person(1, "Вадим Ветров", tg="5"), _person(2, "Vadim Vetrov")], [2, 1]),
    ("что писал Дмитрий Ветров", [_person(1, "Дмитрий Ветров"), _person(2, "Дмитрий", "Dima Vetrov", "Дмитрий Ветров")], [2, 1]),
    ("что писал Вадим Ветров", [_person(1, "Ветров Вадим"), _person(2, "Вадим Ветров Олегович")], [2, 1]),
    # разные люди на том же слове
    ("письма от Ветрова", [_person(1, "Олег Ветров"), _person(2, "Вадим Ветров")], []),
    ("письма от Ветрова", [_person(1, "Олег Ветров"), _person(2, "Вадим Ветров"), _person(3, "Ветров")], []),
    # одиночное имя в графе не доказывает, что это тот же человек
    ("письма от Дмитрия", [_person(1, "Дмитрий"), _person(2, "Дмитрий Ветров")], []),
    ("что писал Вадим Ветров", [_person(1, "Вадим Олегович Ветров"), _person(2, "Вадим Ильич Ветров")], []),
    # мужское и женское имя с общей формой; однозначная форма выбирает
    ("что известно о Евгении Петрове", [_person(1, "Евгений Петров"), _person(2, "Евгения Петрова")], []),
    ("что известно о Евгении Петрове", [_person(1, "Евгений Петров")], [1]),
    ("договор для Александра Шевченко", [_person(1, "Александр Шевченко"), _person(2, "Александра Шевченко")], []),
    ("письмо Валентину Шевченко", [_person(1, "Валентин Шевченко"), _person(2, "Валентина Шевченко")], []),
    ("что решили с Валентином Шевченко", [_person(1, "Валентин Шевченко"), _person(2, "Валентина Шевченко")], [1]),
    ("что решили с Александрой Шевченко", [_person(1, "Александр Шевченко"), _person(2, "Александра Шевченко")], [2]),
    # тёзки с разными Telegram
    ("что писал Вадим Ветров", [_person(1, "Вадим Ветров", tg="5"), _person(2, "Вадим Ветров", tg="6")], []),
    # названы двое — это не неоднозначность
    ("что решили Вадим Ветров и Олег Снегов", [_person(1, "Вадим Ветров"), _person(2, "Олег Снегов")], [2, 1]),
    # владелец не считается
    ("что писал Вадим Ветров", [_person(1, "Вадим Ветров", tg="18")], []),
])
async def test_only_an_unambiguous_person_is_taken(monkeypatch, question, people, expected):
    assert await _resolve(monkeypatch, question, people) == expected


@pytest.mark.asyncio
async def test_pair_rejected_by_the_owner_is_two_people(monkeypatch):
    people = [_person(1, "Вадим Ветров"), _person(2, "Vadim Vetrov")]
    assert await _resolve(monkeypatch, "что писал Вадим Ветров", people, {(1, 2)}) == []


@pytest.mark.asyncio
async def test_lookup_failure_gives_no_focus_and_keeps_the_question_out_of_the_log(
        monkeypatch, caplog):
    error = OperationalError("SELECT", {"rx": "ветров"}, RuntimeError("ветров"))
    monkeypatch.setattr(person_search, "get_session", lambda: _Session(error=error))
    assert await person_search.person_pool("с Вадимом Ветровым", ts_query="", q_vec=None) == []
    assert "people lookup failed (RuntimeError)" in caplog.text
    assert "етров" not in caplog.text


@pytest.mark.asyncio
async def test_person_statements_run_under_the_search_budget(monkeypatch):
    session = _Session({7: 12})
    monkeypatch.setattr(person_search, "get_session", lambda: session)
    monkeypatch.setattr(person_scope, "find_people_by_name_pattern",
                        AsyncMock(return_value=[_person(7, "Вадим Ветров")]))
    seen: list[int] = []
    monkeypatch.setattr(person_search, "Deadline", lambda ms: seen.append(ms) or Deadline(ms))
    monkeypatch.setattr(person_search, "fetch_person_rows", AsyncMock(return_value=[]))
    for budget in (LIVE, DEFAULT):
        await person_search.person_pool("с Вадимом Ветровым", ts_query="", q_vec=None, budget=budget)
    assert seen == [LIVE.fts_timeout_ms, vectors.ANN_STATEMENT_TIMEOUT_MS]
    first = session.statements[:3]
    assert "statement_timeout" in first[0] and "lock_timeout" in first[1]
    assert sum("statement_timeout" in q for q in session.statements) == 6  # перед каждым из трёх


@pytest.mark.asyncio
@pytest.mark.parametrize(("question", "error"), [
    ("о чём договор аренды виллы", None),
    ("о чём договор с Вадимом Ветровым", OperationalError("x", {}, RuntimeError("down"))),
    ("о чём договор с Вадимом Ветровым", ConnectionRefusedError("down")),
])
async def test_run_search_without_a_person_is_unchanged(monkeypatch, question, error):
    """Человека в вопросе нет или его поиск сломан — ответ побайтно тот же, что без этой ветки."""
    rows = [_cand(1, 1, rank=0.3), _cand(2, 200, rank=0.2), _cand(3, 5)]
    fetch = AsyncMock(side_effect=lambda **_: Candidates(list(rows), "fts"))
    monkeypatch.setattr(search_service, "fetch_candidates", fetch)
    monkeypatch.setattr(search_service, "drop_frequent_terms", AsyncMock(side_effect=lambda q, _: q))
    monkeypatch.setattr(search_service, "embed_query", AsyncMock(return_value=None))
    session = _Session(error=error)
    monkeypatch.setattr(person_search, "get_session", lambda: session)
    query = SearchQuery(q=question, retrieve_only=True)
    got = await search_service.run_search(query)
    monkeypatch.setattr(search_service, "person_pool", AsyncMock(return_value=[]))
    before = await search_service.run_search(query)
    assert [r.event_id for r in got.results] == [r.event_id for r in before.results] == [1, 2, 3]
    assert [round(r.score, 3) for r in got.results] == [round(r.score, 3) for r in before.results]
    assert fetch.await_args_list[0] == fetch.await_args_list[1]
    assert bool(session.statements) == bool(error)


def test_person_pool_goes_first_and_becomes_the_focus():
    found = Candidates([_cand(1, 1), _cand(2, 3)], "fts")
    focus = person_search.merge_focus(found, [_cand(2, 3), _cand(9, 50)])
    assert focus == frozenset({2, 9})
    assert [c.id for c in found.rows] == [2, 9, 1]
    assert person_search.merge_focus(found, []) == frozenset()


def test_exact_ticket_hit_keeps_its_rank_inside_the_focus():
    """«что писал Вадим про SIN-4905»: его сообщение с тикетом есть в обеих выборках."""
    his, other = _cand(1, 3, rank=IDENTIFIER_RANK), _cand(2, 4, rank=IDENTIFIER_RANK)
    found = Candidates([other, his._replace(vec_sim=0.2), _cand(3, 1, rank=0.5)], "fts+ticket")
    focus = person_search.merge_focus(found, [_cand(1, 3, rank=0.1)._replace(vec_sim=0.6), _cand(4, 1)])
    assert focus == {1, 4}
    merged = {c.id: c for c in found.rows}
    assert (merged[1].rank, merged[1].vec_sim) == (IDENTIFIER_RANK, 0.6)
    ranked = [c.id for _, c in score_candidates(found.rows, None, [], recency=0.5, now=NOW, focus=focus)]
    assert ranked[:2] == [1, 2]


def test_merge_keeps_the_better_of_rank_and_similarity_or_none():
    found = Candidates([_cand(1, 1, rank=None), _cand(2, 1, rank=0.2)], "fts")
    person_search.merge_focus(found, [_cand(1, 1, rank=None), _cand(2, 1, rank=0.7)._replace(vec_sim=0.4)])
    assert [(c.rank, c.vec_sim) for c in found.rows] == [(None, None), (0.7, 0.4)]


def test_person_sql_reads_only_the_persons_events():
    from brain_search.person_rows import person_rows_sql

    sql = str(person_rows_sql(with_words=True, with_vec=True))
    assert "entity_id IN" in sql and "ORDER BY lnk.event_id DESC" in sql
    assert "ts_rank" in sql and "embedding_vec" in sql
    assert "ts_rank" not in str(person_rows_sql(with_words=False, with_vec=False))


def test_person_sql_applies_the_main_contract_before_the_limit():
    from brain_search.person_rows import person_rows_sql
    from brain_search.retrieval_filters import semantic_filter

    allowed, params = semantic_filter(SimpleNamespace(name="itstep"),
                                      (NOW - timedelta(days=30), NOW))
    sql = str(person_rows_sql(with_words=False, with_vec=False, allowed=allowed))
    ids = sql[sql.index("WITH ids AS"):sql.index("pool AS")]
    assert "lnk.scope_ok" in ids and allowed in ids and ids.index(allowed) < ids.index("LIMIT")
    assert ":pname" in allowed and ":t_start" in allowed and "hidden" in allowed
    assert {"pname", "t_start", "t_end"} <= set(params)


@pytest.mark.asyncio
async def test_person_pool_passes_project_and_window(monkeypatch):
    seen: dict = {}

    async def fake_rows(_s, people, **kwargs):
        seen.update(kwargs, people=people)
        return []

    monkeypatch.setattr(person_search, "resolve_people", AsyncMock(return_value=[7]))
    monkeypatch.setattr(person_search, "get_session", _Session)
    monkeypatch.setattr(person_search, "fetch_person_rows", fake_rows)
    project, window = SimpleNamespace(name="itstep"), (NOW - timedelta(days=7), NOW)
    await person_search.person_pool("с Ольгой Крячко", ts_query="", q_vec=None,
                                    project=project, time_range=window)
    assert seen["project"] is project and seen["time_range"] == window and seen["people"] == [7]
