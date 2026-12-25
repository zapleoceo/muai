"""Запросы, которые НЕ МОГУТ исполниться на SQLite — и потому не исполнялись
ни одним тестом.

Покрытие честно показывало 0% по телу `dashboard.stats._compute_stats` и по
телу `brain_search.search`: на тестовой SQLite они падают на первой же
конструкции (`FILTER (WHERE …)` ещё пройдёт, а `to_tsvector`, `= ANY(:ids)`
и `NOW()` — нет), поэтому их просто никто не звал. Здесь они выполняются на
том же образе, что в проде.
"""
from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from vera_shared.timeutil import utc_naive_now

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://vera:test@localhost:5433/vera_test",
)

# tests/unit/conftest.py сюда не применяется — свои дефолты окружения.
SECRET = "test-internal-secret"

pytestmark = pytest.mark.skipif(
    not os.environ.get("RUN_INTEGRATION_TESTS"),
    reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL",
)


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("TOKEN_SECRET", "test-secret-for-integration")
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    import vera_shared.db.engine as engine_mod
    from vera_shared.db import vectors

    # reset_schema заводит колонку halfvec(3), а не боевую halfvec(1024)
    monkeypatch.setattr(vectors, "VEC_DIMS", 3)

    # Импорт ВСЕХ модулей моделей обязателен: Base.metadata знает только
    # про те таблицы, чьи классы уже импортированы. Без models_graph
    # create_all молча не создаёт entities/entity_aliases/memberships.
    from vera_shared.db import models, models_graph, models_sources  # noqa: F401
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


@pytest.mark.asyncio
async def test_veranda_recipient_in_shared_mailbox(pg_db, monkeypatch):
    from brain_triage.project_override import apply_project_override
    from sqlalchemy import select
    from vera_shared.db.models import EventRow

    monkeypatch.setenv("VERANDA_PAYMENT_MAILBOX", "payments+1@example.invalid")
    async with pg_db() as s:
        rows = [EventRow(source="gmail", source_event_id=tag, account="main", project="personal",
                         metadata_={"to": f"Shop <Payments+{tag}@example.invalid>"},
                         occurred_at=utc_naive_now(), triage_status="done") for tag in ("1", "11")]
        s.add_all(rows)
        await s.flush()
        ids = [row.id for row in rows]
    await apply_project_override(ids)
    await apply_project_override(ids)
    async with pg_db() as s:
        found = await s.execute(select(EventRow.source_event_id, EventRow.project).where(EventRow.id.in_(ids)))
        assert dict(found.tuples().all()) == {"1": "veranda", "11": "personal"}


@pytest.mark.asyncio
async def test_telegram_sepay_project_override_respects_trusted_work_membership(pg_db):
    from brain_triage.project_override import apply_project_override
    from sqlalchemy import select
    from vera_shared.db.models import EventRow, ProjectMembershipRow

    source_meta = {
        "sender_username": "autopay_telebot",
        "sender_id": 5683180860,
        "direction": "received",
        "chat_id": -1004987654321,
    }
    cases = (
        ("initial-model-guess", "other", {}, "personal", "veranda"),
        ("already-veranda", "veranda", {}, "personal", "veranda"),
        ("different-sender", "family", {"sender_id": 123}, "personal", "family"),
        ("untrusted-veranda", "veranda", {"sender_username": "another_bot"}, "personal", "other"),
        ("trusted-work-chat", "veranda", {"chat_id": -1004141234567}, "personal", "itstep"),
        ("trusted-work-account", "veranda", {}, "work@example.invalid", "itstep"),
    )
    now = utc_naive_now()
    async with pg_db() as s:
        s.add_all([
            ProjectMembershipRow(project="itstep", kind="chat", key="4141234567", source="telegram"),
            ProjectMembershipRow(project="itstep", kind="account", key="work@example.invalid",
                                 source="account_rule"),
        ])
        events = [
            EventRow(source="telegram", source_event_id=key, account=account, project=initial,
                     metadata_={**source_meta, **overrides}, occurred_at=now, triage_status="done")
            for key, initial, overrides, account, _ in cases
        ]
        s.add_all(events)
        await s.flush()
        ids = [event.id for event in events]

    await apply_project_override(ids)
    await apply_project_override(ids)

    async with pg_db() as s:
        found = await s.execute(select(EventRow.source_event_id, EventRow.project))
        assert dict(found.tuples().all()) == {
            key: expected for key, _, _, _, expected in cases
        }


# ─── dashboard.stats._compute_stats ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_compute_stats_runs_and_aggregates(pg_db):
    """`COUNT(*) FILTER (WHERE …)` по группам плюс окно по usage_log."""
    from dashboard import stats
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow, UsageLogRow

    now = utc_naive_now()
    async with get_session() as s:
        for i in range(4):
            s.add(EventRow(source="telegram", source_event_id=f"t{i}",
                           content_text="x", occurred_at=now,
                           received_at=now, triage_status="done"))
        s.add(EventRow(source="gmail", source_event_id="g1", content_text="x",
                       occurred_at=now, received_at=now, triage_status="pending"))
        s.add(EventRow(source="gmail", source_event_id="g2", content_text="x",
                       occurred_at=now, received_at=now, triage_status="error"))
        s.add(UsageLogRow(provider="broker", model="m", capability="chat:fast",
                          cost_usd=0.25, workflow="triage", created_at=now))

    got = await stats.get_stats(force=True)

    assert got["total"] == 6
    assert got["done"] == 4
    assert got["pending"] == 1
    assert got["error"] == 1
    assert got["backlog_total"] == 2
    assert dict(got["sources_top"]) == {"telegram": 4, "gmail": 2}
    assert got["cost_today"] == pytest.approx(0.25)
    assert got["triage_1h"] == 1


@pytest.mark.asyncio
async def test_usage_log_window_excludes_old_rows(pg_db):
    """Окно `WHERE created_at >= :month` не должно менять цифры — всё, что
    считается FILTER'ами, внутри него. Строка старше окна в месячную сумму
    не входит и раньше не входила."""
    from dashboard import stats
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import UsageLogRow

    now = utc_naive_now()
    async with get_session() as s:
        s.add(UsageLogRow(provider="b", model="m", capability="c",
                          cost_usd=1.0, workflow="triage", created_at=now))
        s.add(UsageLogRow(provider="b", model="m", capability="c",
                          cost_usd=99.0, workflow="triage",
                          created_at=now - timedelta(days=120)))

    got = await stats.get_stats(force=True)
    assert got["cost_month"] == pytest.approx(1.0), "старая строка попала в месяц"


# ─── brain_search.search ────────────────────────────────────────────────────


def _stub_llm(bs, monkeypatch):
    """Брокера в тесте нет. Шов синтеза живёт в synthesis, а не в app —
    после разбора app.py на модули подменять надо там."""
    from brain_search import pipeline, self_context, synthesis

    async def _no_embed(_texts):
        raise pipeline.LLMCallFailed("нет брокера в тесте")

    async def _synth(**_kw):
        return "ответ", {"provider": "test", "cost_usd": 0.0}

    monkeypatch.setattr(pipeline, "embed", _no_embed)
    monkeypatch.setattr(synthesis, "chat_async", _synth)
    monkeypatch.setenv("INTERNAL_SECRET", SECRET)
    self_context.forget()          # кэш переживает базу теста


@pytest.mark.asyncio
async def test_search_fts_branch_runs_on_russian_config(pg_db, monkeypatch):
    """`to_tsvector('russian') @@ to_tsquery('russian', …)` — на SQLite это
    `no such function`, поэтому FTS-ветка поиска не исполнялась никогда."""
    from brain_search import app as bs
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow

    now = utc_naive_now()
    async with get_session() as s:
        s.add(EventRow(source="telegram", source_event_id="s1",
                       content_text="Договорились о встрече по проекту в Джакарте",
                       occurred_at=now, received_at=now, triage_status="done"))
        s.add(EventRow(source="telegram", source_event_id="s2",
                       content_text="Прогноз погоды на выходные",
                       occurred_at=now, received_at=now, triage_status="done"))

    _stub_llm(bs, monkeypatch)

    res = await bs.search(bs.SearchQuery(q="встреча по проекту", use_agent=False),
                          x_internal_secret=SECRET)

    found = {r.event_id for r in res.results}
    ids = {}
    async with get_session() as s:
        from sqlalchemy import select
        for r in (await s.execute(select(EventRow))).scalars().all():
            ids[r.source_event_id] = r.id
    assert ids["s1"] in found, "русский стеммер не нашёл прямое совпадение"


async def _fts_found(texts: dict[str, str], ts_query: str) -> list[str]:
    """source_event_id строк, отобранных FTS-веткой retrieval, в её порядке."""
    from brain_search import retrieval
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow

    now = utc_naive_now()
    async with get_session() as s:
        # разное время: равный ts_rank (0.0608 у r1 и r3) рвётся по occurred_at
        for i, (sid, body) in enumerate(texts.items()):
            s.add(EventRow(source="gmail", source_event_id=sid, content_text=body,
                           occurred_at=now - timedelta(minutes=i), received_at=now,
                           triage_status="done"))
    found = await retrieval.fetch_candidates(
        ts_query=ts_query, acc_words=[], time_range=None, project=None,
        q_vec=None, limit=50)
    async with get_session() as s:
        from sqlalchemy import select
        by_id = {r.id: r.source_event_id
                 for r in (await s.execute(select(EventRow))).scalars().all()}
    return [by_id[r[0]] for r in found.rows]


@pytest.mark.asyncio
async def test_fts_english_morphology(pg_db):
    got = await _fts_found({"en": "Your payment was received", "x": "погода"},
                           "payments:*")
    assert got == ["en"]


@pytest.mark.asyncio
async def test_fts_indonesian_morphology(pg_db):
    """`russian` не стеммит индонезийский: pembayaran → bayar даёт только
    вторая конфигурация (fts.FTS_CONFIGS)."""
    got = await _fts_found({"id": "Orang tua sudah membayar uang sekolah",
                            "x": "Прогноз погоды"}, "pembayaran:*")
    assert got == ["id"]


@pytest.mark.asyncio
async def test_fts_ukrainian_exact_token(pg_db):
    got = await _fts_found({"uk": "Зустріч перенесли на п'ятницю", "x": "погода"},
                           "зустріч:*")
    assert got == ["uk"]


@pytest.mark.asyncio
async def test_fts_russian_stemming_and_order_unchanged(pg_db):
    """Русские совпадения ранжируются ровно как при одной `russian`:
    сравниваем порядок с эталонным ORDER BY ts_rank(russian)."""
    from sqlalchemy import text
    from vera_shared.db.engine import get_session

    texts = {"r1": "Оплатой занялся бухгалтер",
             "r2": "оплата оплаты оплатой — снова про оплату счёта",
             "r3": "Счёт на оплату за сентябрь и ещё немного слов вокруг",
             "x": "Прогноз погоды"}
    got = await _fts_found(texts, "оплата:*")
    async with get_session() as s:
        ref = (await s.execute(text(
            "SELECT source_event_id FROM events"
            " WHERE to_tsvector('russian', content_text) @@ to_tsquery('russian', :q)"
            " ORDER BY ts_rank(to_tsvector('russian', content_text),"
            " to_tsquery('russian', :q)) DESC, occurred_at DESC"), {"q": "оплата:*"})).scalars().all()
    assert set(got) == {"r1", "r2", "r3"}
    assert got == list(ref)


@pytest.mark.asyncio
async def test_fts_finds_a_word_said_once_and_absent_from_the_summary(pg_db):
    """Регрессия 17.09.2026 (событие 483722, созвон 118 минут).

    В `content_text` у голосового события лежит выжимка, и фамилия, названная
    в разговоре один раз, в неё не попадает: полнотекст по одной колонке
    давал 0 строк, а вектор строится из той же выжимки — сказанное не
    находилось НИКАКИМ способом. Здесь слово есть только в `transcript_text`.
    """
    from brain_search import retrieval
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow

    now = utc_naive_now()
    async with get_session() as s:
        s.add(EventRow(
            source="voice", source_event_id="call",
            content_text="Обсудили сроки и бюджет. Темы: CRM; Дешборд",
            transcript_text="а давайте спросим у Татьяны Елигоровой про дешборд",
            occurred_at=now, received_at=now, triage_status="done"))
        s.add(EventRow(source="gmail", source_event_id="other",
                       content_text="Прогноз погоды на выходные",
                       occurred_at=now - timedelta(minutes=1), received_at=now,
                       triage_status="done"))

    found = await retrieval.fetch_candidates(
        ts_query="елигоровой:*", acc_words=[], time_range=None, project=None,
        q_vec=None, limit=50)

    async with get_session() as s:
        from sqlalchemy import select
        by_id = {r.id: r.source_event_id
                 for r in (await s.execute(select(EventRow))).scalars().all()}
    assert [by_id[r[0]] for r in found.rows] == ["call"]


@pytest.mark.asyncio
async def test_transcript_match_does_not_outrank_a_summary_match(pg_db):
    """Выжимка остаётся основным сигналом: её ранг считается первым, поэтому
    событие, у которого слово в выжимке, стоит выше найденного по стенограмме.
    """
    from brain_search import retrieval
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow

    now = utc_naive_now()
    async with get_session() as s:
        s.add(EventRow(source="voice", source_event_id="verbatim",
                       content_text="Обсудили планы",
                       transcript_text="ну и про дешборд там тоже немного",
                       occurred_at=now, received_at=now, triage_status="done"))
        s.add(EventRow(source="gmail", source_event_id="summary",
                       content_text="дешборд дешборда дешборду — весь текст про дешборд",
                       occurred_at=now - timedelta(minutes=1), received_at=now,
                       triage_status="done"))

    found = await retrieval.fetch_candidates(
        ts_query="дешборд:*", acc_words=[], time_range=None, project=None,
        q_vec=None, limit=50)

    async with get_session() as s:
        from sqlalchemy import select
        by_id = {r.id: r.source_event_id
                 for r in (await s.execute(select(EventRow))).scalars().all()}
    assert [by_id[r[0]] for r in found.rows] == ["summary", "verbatim"]


@pytest.mark.asyncio
async def test_search_time_window_branch(pg_db, monkeypatch):
    """Темпоральная ветка: события вне окна не попадают в выдачу."""
    from brain_search import app as bs
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow

    now = utc_naive_now()
    async with get_session() as s:
        s.add(EventRow(source="telegram", source_event_id="today",
                       content_text="сегодняшняя запись про отчёт",
                       occurred_at=now, received_at=now, triage_status="done"))
        s.add(EventRow(source="telegram", source_event_id="ancient",
                       content_text="прошлогодняя запись про отчёт",
                       occurred_at=now - timedelta(days=400),
                       received_at=now, triage_status="done"))

    _stub_llm(bs, monkeypatch)

    res = await bs.search(bs.SearchQuery(q="что было сегодня", use_agent=False),
                          x_internal_secret=SECRET)

    previews = " ".join(r.content_preview for r in res.results)
    assert "прошлогодняя" not in previews


# ─── graph_repo: = ANY / expanding IN и degree ──────────────────────────────


@pytest.mark.asyncio
async def test_graph_snapshot_on_postgres(pg_db):
    """Тот же снапшот, что гоняется на SQLite в юнит-тестах, но на настоящем
    диалекте: expanding bindparam в IN, jsonb `attributes->>`, GROUP BY."""
    from vera_shared.graph import repo

    a = await repo.upsert_entity(type="person", name="A", source="s", identifier="a",
                                 attributes={"username": "aaa", "tg_id": 1})
    b = await repo.upsert_entity(type="org", name="B", source="s", identifier="b")
    c = await repo.upsert_entity(type="person", name="C", source="s", identifier="c")
    await repo.upsert_relationship(subject_entity_id=a, object_entity_id=b,
                                   predicate="works_at", confidence=0.8)
    await repo.upsert_relationship(subject_entity_id=a, object_entity_id=c,
                                   predicate="friend_of", confidence=0.7)
    await repo.upsert_membership(parent_entity_id=b, child_entity_id=c, source="s")

    snap = await repo.graph_snapshot(min_degree=1, limit=100)
    by_id = {n["id"]: n for n in snap["nodes"]}

    assert set(by_id) == {a, b, c}
    assert by_id[a]["degree"] == 2
    assert by_id[b]["degree"] == 2      # ребро + членство (родитель)
    assert by_id[c]["degree"] == 2      # ребро + членство (ребёнок)
    assert by_id[a]["username"] == "aaa"    # attributes->>'username'
    assert by_id[a]["tg_id"] == "1"
    assert len(snap["edges"]) == 3      # 2 связи + membership как member_of


@pytest.mark.asyncio
async def test_find_project_chats_matches_membership_to_graph(pg_db):
    """`'chat:' || pm.key` и `attributes->>'tg_id'` — запрос жил в воркере
    ingestor-telegram и джойнил entity_aliases с entities напрямую."""
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import ProjectMembershipRow
    from vera_shared.graph import repo

    grp = await repo.upsert_entity(type="supergroup", name="ITSTEP HQ",
                                   source="telegram", identifier="chat:-100777",
                                   attributes={"tg_id": -100777})
    await repo.upsert_entity(type="person", name="Кто-то",
                             source="telegram", identifier="user:5",
                             attributes={"tg_id": 5})
    async with get_session() as s:
        s.add(ProjectMembershipRow(kind="chat", key="-100777",
                                   project="itstep", source="folder"))
        # аккаунт того же проекта не должен попасть в выборку чатов
        s.add(ProjectMembershipRow(kind="account", key="mail@x",
                                   project="itstep", source="folder"))

    chats = await repo.find_project_chats()

    assert [c["entity_id"] for c in chats] == [grp]
    assert chats[0]["tg_id"] == "-100777"
    assert chats[0]["type"] == "supergroup"


@pytest.mark.parametrize(("question", "mode"), [
    ("встреча по проекту", "fts"),          # есть слова → FTS
    ("что было вчера", "time"),             # только окно
    ("", "recent"),                         # ни слов, ни окна, ни вектора
])
@pytest.mark.asyncio
async def test_retrieval_picks_the_expected_branch(pg_db, question, mode):
    """Ветка выборки перестала быть неявной: раньше это были шесть похожих
    SELECT'ов подряд, и понять, в какой ты, можно было только сравнив их."""
    from brain_search.pipeline import query_terms
    from brain_search.query_parse import parse_time_range
    from brain_search.retrieval import fetch_candidates

    ts, acc = query_terms(question)
    found = await fetch_candidates(
        ts_query=ts, acc_words=acc, time_range=parse_time_range(question),
        project=None, q_vec=None, limit=15,
    )
    assert found.mode == mode


@pytest.mark.asyncio
async def test_vector_branch_keeps_recent_unembedded_events(pg_db):
    """A newly received event remains a candidate while embedding is pending."""
    from brain_search.retrieval import fetch_candidates
    from sqlalchemy import text as sa_text
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow

    if not await _apply_pgvector_migration():
        pytest.skip("расширение vector недоступно в этой сборке Postgres")
    now = utc_naive_now()
    async with get_session() as s:
        with_emb = EventRow(source="telegram", source_event_id="has",
                            content_text="с вектором", occurred_at=now,
                            received_at=now, triage_status="done")
        s.add(with_emb)
        s.add(EventRow(source="telegram", source_event_id="none",
                       content_text="без вектора", occurred_at=now,
                       received_at=now, triage_status="done"))
        await s.flush()
        await s.execute(sa_text(
            "INSERT INTO event_embeddings (event_id, embedding_vec)"
            " VALUES (:i, CAST('[0.1,0.2,0]' AS halfvec))"), {"i": with_emb.id})

    found = await fetch_candidates(ts_query="", acc_words=[], time_range=None,
                                   project=None, q_vec=[0.1, 0.2, 0.0], limit=15)

    assert found.mode == "vector+recent"
    by_source_id = {r.source_event_id: r for r in found.rows}
    assert set(by_source_id) == {"has", "none"}
    assert by_source_id["has"].vec_sim is not None
    assert by_source_id["none"].vec_sim is None


# ─── pgvector: миграция 030 ─────────────────────────────────────────────────
# Расширение объявлено в VERA.md и в образе базы, но не использовалось: колонка
# была JSONB, ANN-индекса не было, косинус считался циклом на Python в двух
# местах. Тесты проверяют ОБА состояния перехода — до бэкфила и после.


async def _apply_pgvector_migration() -> bool:
    """Есть ли в тестовой базе `embedding_vec` (её добавляет reset_schema).
    False — расширения нет в сборке Postgres."""
    from sqlalchemy import text as sa_text
    from vera_shared.db.engine import get_session

    async with get_session() as s:
        return (await s.execute(sa_text(
            "SELECT 1 FROM information_schema.columns"
            " WHERE table_name = 'event_embeddings' AND column_name = 'embedding_vec'"
        ))).scalar_one_or_none() is not None


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    return dot / ((sum(x * x for x in a) ** 0.5) * (sum(y * y for y in b) ** 0.5))


@pytest.mark.asyncio
async def test_nearest_neighbour_by_index_matches_python_cosine(pg_db):
    """Главное свойство миграции: ответ не должен измениться. Оператор <=> —
    косинусное РАССТОЯНИЕ, поэтому сходство = 1 - расстояние; перепутать знак
    здесь легко, и тогда дедуп начнёт считать похожими самые ДАЛЁКИЕ факты."""
    from sqlalchemy import text as sa_text
    from vera_shared.db.engine import get_session
    from vera_shared.db.vectors import as_pg_vector

    if not await _apply_pgvector_migration():
        pytest.skip("расширение vector недоступно в этой сборке Postgres")

    query = [1.0, 0.0, 0.0]
    corpus = {
        # 0.9997 — уровень настоящего почти-дубля факта, выше порога 0.92
        "почти то же": [0.999, 0.026, 0.0],
        "перпендикуляр": [0.0, 1.0, 0.0],
        "напротив": [-1.0, 0.0, 0.0],
    }
    from vera_shared.db.models import EventRow

    now = utc_naive_now()
    async with get_session() as s:
        for label, vec in corpus.items():
            ev = EventRow(source="claude", source_event_id=label, category="fact",
                          content_text=label, occurred_at=now, received_at=now,
                          triage_status="done")
            s.add(ev)
            await s.flush()
            await s.execute(sa_text(
                "INSERT INTO event_embeddings (event_id, embedding_vec)"
                " VALUES (:i, CAST(:v AS halfvec))"),
                {"i": ev.id, "v": as_pg_vector(vec)})

        row = (await s.execute(sa_text("""
            SELECT e.source_event_id, 1 - (ee.embedding_vec <=> CAST(:q AS halfvec))
            FROM events e JOIN event_embeddings ee ON ee.event_id = e.id
            ORDER BY ee.embedding_vec <=> CAST(:q AS halfvec) LIMIT 1
        """), {"q": as_pg_vector(query)})).one()

    assert row[0] == "почти то же", "индекс выбрал не ближайшего"
    # та же величина, что дал бы питоновский перебор — знак не перепутан
    assert row[1] == pytest.approx(_cosine(query, corpus["почти то же"]), abs=1e-3)
    # и она проходит порог дедупа, ради которого всё это и считается
    from vera_shared.memory.neighbour import AMBIGUOUS_THRESHOLD
    assert row[1] >= AMBIGUOUS_THRESHOLD


def _backfill_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "backfill_pgvector",
        Path(__file__).resolve().parents[2] / "scripts" / "backfill_pgvector.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def _insert_embeddings(vecs: list[list[float]], *, content=None) -> list[int]:
    from sqlalchemy import text as sa_text
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow
    from vera_shared.db.vectors import as_pg_vector

    now = utc_naive_now()
    ids = []
    async with get_session() as s:
        for i, vec in enumerate(vecs):
            ev = EventRow(source="gmail", source_event_id=f"e{i}", category="mail",
                          content_text=(content or {}).get(i, f"письмо {i}"),
                          occurred_at=now, received_at=now, triage_status="done")
            s.add(ev)
            await s.flush()
            await s.execute(sa_text(
                "INSERT INTO event_embeddings (event_id, embedding_vec)"
                " VALUES (:i, CAST(:v AS halfvec))"), {"i": ev.id, "v": as_pg_vector(vec)})
            ids.append(ev.id)
    return ids


async def _build_ann_index(monkeypatch, mod) -> None:
    from vera_shared.db import vectors

    monkeypatch.setattr(vectors, "VEC_DIMS", 3)
    await mod.build_index(3, 64)


@pytest.mark.asyncio
async def test_ann_index_builds_concurrently_and_is_detected(pg_db, monkeypatch):
    from vera_shared.db import vectors

    if not await _apply_pgvector_migration():
        pytest.skip("расширение vector недоступно в этой сборке Postgres")
    mod = _backfill_module()
    await _insert_embeddings([[1, 0, 0], [0, 1, 0]])

    assert await vectors.index_is_valid(vectors.ANN_INDEX) is False, "индекса ещё нет"
    await _build_ann_index(monkeypatch, mod)
    assert await vectors.index_is_valid(vectors.ANN_INDEX) is True
    await mod.build_index(3, 64)                    # повторно — без ошибки
    assert (await mod.status(3))["index"].startswith("валиден")


@pytest.mark.asyncio
async def test_search_finds_text_with_no_shared_words(pg_db, monkeypatch):
    """Ради этого всё и делалось: полнотекст по «аренда» письмо «invoice for
    the villa» не находит, а ANN — находит, и косинус приходит из БД."""
    from brain_search.retrieval import fetch_candidates
    from brain_search.scoring import score_rows

    if not await _apply_pgvector_migration():
        pytest.skip("расширение vector недоступно в этой сборке Postgres")
    mod = _backfill_module()
    ids = await _insert_embeddings(
        [[0.1, 1, 0], [1, 0.05, 0], [-1, 0, 0]],
        content={0: "аренда офиса продлена", 1: "invoice for the villa",
                 2: "совсем другое"})
    await _build_ann_index(monkeypatch, mod)

    found = await fetch_candidates(ts_query="аренда:*", acc_words=[],
                                   time_range=None, project=None,
                                   q_vec=[1.0, 0.0, 0.0], limit=15)
    got = {r[0]: r for r in found.rows}
    assert found.mode == "fts"
    assert ids[0] in got, "полнотекстовый режим потерялся"
    assert ids[1] in got, "смысловой кандидат без общих слов не найден"
    assert got[ids[1]].vec_sim == pytest.approx(0.9988, abs=1e-3)
    ranked = score_rows(found.rows, [1.0, 0.0, 0.0], [])
    assert ranked[0][1]["event_id"] == ids[1]


@pytest.mark.asyncio
async def test_search_degrades_while_embeddings_table_is_locked(pg_db, monkeypatch):
    """VACUUM FULL event_embeddings держит ACCESS EXCLUSIVE (runbook): поиск
    не виснет, а за lock_timeout уходит на полнотекст без вектора."""
    import time

    from brain_search.retrieval import fetch_candidates
    from sqlalchemy import text as sa_text
    from vera_shared.db import vectors
    from vera_shared.db.engine import get_engine

    if not await _apply_pgvector_migration():
        pytest.skip("расширение vector недоступно в этой сборке Postgres")
    monkeypatch.setattr(vectors, "LOCK_TIMEOUT_MS", 300)
    ids = await _insert_embeddings([[1, 0, 0]], content={0: "аренда"})

    async with get_engine().connect() as blocker:
        await blocker.execute(sa_text("LOCK TABLE event_embeddings IN ACCESS EXCLUSIVE MODE"))
        started = time.monotonic()
        found = await fetch_candidates(ts_query="аренда:*", acc_words=[],
                                       time_range=None, project=None,
                                       q_vec=[1.0, 0.0, 0.0], limit=15)
        elapsed = time.monotonic() - started
        await blocker.rollback()

    assert [r[0] for r in found.rows] == ids, "полнотекстовый результат потерян"
    assert found.rows[0].vec_sim is None
    assert elapsed < 5, "поиск ждал блокировку вместо деградации"


@pytest.mark.asyncio
async def test_recall_check_matches_exact_search_on_small_corpus(pg_db, monkeypatch):
    if not await _apply_pgvector_migration():
        pytest.skip("расширение vector недоступно в этой сборке Postgres")
    mod = _backfill_module()
    import random
    rnd = random.Random(7)   # без равных расстояний: иначе top-k неоднозначен
    await _insert_embeddings(
        [[round(rnd.gauss(0, 1), 4) for _ in range(3)] for _ in range(40)])
    await _build_ann_index(monkeypatch, mod)
    # oversample больше корпуса — грубый шаг отдаёт всё, пересчёт точен
    assert await mod.recall(5, 100, 3, k=5) == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_remember_dedup_uses_the_vector_branch(pg_db, monkeypatch):
    """`find_neighbour` на колонке vector: тот же вердикт, что и
    питоновский перебор, но одним обращением к индексу."""
    from sqlalchemy import text as sa_text
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow
    from vera_shared.db.vectors import as_pg_vector

    if not await _apply_pgvector_migration():
        pytest.skip("расширение vector недоступно в этой сборке Postgres")

    from vera_shared.memory import neighbour as nb

    near, far = [0.999, 0.026, 0.0], [0.0, 1.0, 0.0]
    now = utc_naive_now()
    async with get_session() as s:
        for sid, vec in (("близкий", near), ("далёкий", far)):
            ev = EventRow(source="claude", source_event_id=sid, category="fact",
                          content_text=sid, occurred_at=now, received_at=now,
                          triage_status="done")
            s.add(ev)
            await s.flush()
            await s.execute(sa_text(
                "INSERT INTO event_embeddings (event_id, embedding_vec)"
                " VALUES (:i, CAST(:v AS halfvec))"),
                {"i": ev.id, "v": as_pg_vector(vec)})
            if sid == "близкий":
                near_id = ev.id

    async def _embed(_t):
        return [[1.0, 0.0, 0.0]]

    monkeypatch.setattr(nb, "embed", _embed)

    q_vec, match = await nb.find_neighbour("почти тот же факт", ("claude",))

    assert q_vec == [1.0, 0.0, 0.0]
    assert match is not None, "почти-дубль не найден через индекс"
    assert match.event_id == near_id
    assert match.similarity >= nb.AMBIGUOUS_THRESHOLD


@pytest.mark.asyncio
async def test_remember_dedup_returns_none_when_nothing_is_close(pg_db, monkeypatch):
    """Порог обязан работать в обе стороны: далёкий факт — не дубль."""
    from sqlalchemy import text as sa_text
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow
    from vera_shared.db.vectors import as_pg_vector

    if not await _apply_pgvector_migration():
        pytest.skip("расширение vector недоступно в этой сборке Postgres")

    from vera_shared.memory import neighbour as nb

    now = utc_naive_now()
    async with get_session() as s:
        ev = EventRow(source="claude", source_event_id="далёкий", category="fact",
                      content_text="про другое", occurred_at=now, received_at=now,
                      triage_status="done")
        s.add(ev)
        await s.flush()
        await s.execute(sa_text(
            "INSERT INTO event_embeddings (event_id, embedding_vec)"
            " VALUES (:i, CAST(:v AS halfvec))"),
            {"i": ev.id, "v": as_pg_vector([0.0, 1.0, 0.0])})

    monkeypatch.setattr(nb, "embed", lambda _t: _one([[1.0, 0.0, 0.0]]))

    _q, match = await nb.find_neighbour("совсем про другое", ("claude",))
    assert match is None


async def _one(value):
    return value


@pytest.mark.asyncio
async def test_triage_writes_the_vector_column(pg_db, monkeypatch):
    """Новое событие обязано получить вектор в embedding_vec — иначе его не
    увидят ни ANN, ни дедуп remember."""
    from unittest.mock import AsyncMock

    from sqlalchemy import text as sa_text
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow

    if not await _apply_pgvector_migration():
        pytest.skip("расширение vector недоступно в этой сборке Postgres")

    from brain_triage import worker

    now = utc_naive_now()
    async with get_session() as s:
        ev = EventRow(source="telegram", source_event_id="tg:1", account="userbot",
                      category="private", content_text="Игорь работает в Sintegrum",
                      occurred_at=now, received_at=now, triage_status="processing",
                      triage_started_at=now,
                      metadata_={"chat_kind": "private", "owner_participates": True})
        s.add(ev)
        await s.flush()
        await s.refresh(ev)
        s.expunge(ev)

    monkeypatch.setattr(worker, "is_backfill_paused", AsyncMock(return_value=False))
    monkeypatch.setattr(worker, "reserve_backfill_allowance", AsyncMock(return_value=None))
    monkeypatch.setattr(worker, "_claim_batch", AsyncMock(return_value=[ev]))
    monkeypatch.setattr(worker, "_embed_batch", AsyncMock(return_value=[[0.1, 0.2, 0.3]]))
    monkeypatch.setattr(worker, "apply_project_override", AsyncMock())
    monkeypatch.setattr(worker, "_safe_rel_extract", AsyncMock())
    monkeypatch.setattr(worker, "_process_one_with_sem",
                        AsyncMock(return_value=[(ev.id, "done", {"importance": 10}, None)]))
    monkeypatch.setattr(worker, "PACE_BETWEEN_S", 0)

    assert await worker.process_pending() == 1

    async with get_session() as s:
        row = (await s.execute(sa_text(
            "SELECT embedding_vec::text FROM event_embeddings"
            " WHERE event_id = :e"), {"e": ev.id})).one()
    assert [round(float(x), 2) for x in row[0].strip("[]").split(",")] == [0.1, 0.2, 0.3]


# ─── куски длинных событий: миграция 032 ────────────────────────────────────


async def _apply_chunk_migration() -> None:
    from sqlalchemy import text as sa_text
    from vera_shared.db.chunk_vectors import chunk_schema_sql, forget_chunk_capability
    from vera_shared.db.engine import get_session

    async with get_session() as s:
        for stmt in chunk_schema_sql(3):
            await s.execute(sa_text(stmt))
    forget_chunk_capability()


@pytest.mark.asyncio
async def test_long_event_is_found_through_its_chunk_once(pg_db, monkeypatch):
    """Вектор письма целиком далёк от вопроса, а его кусок близок: ANN по
    кускам находит событие, в выдаче оно ОДНО и с косинусом куска."""
    from brain_search.retrieval import fetch_candidates
    from sqlalchemy import text as sa_text
    from vera_shared.db import chunk_vectors

    if not await _apply_pgvector_migration():
        pytest.skip("расширение vector недоступно в этой сборке Postgres")
    await _apply_chunk_migration()
    mod = _backfill_module()
    ids = await _insert_embeddings(
        [[0, 1, 0], [0.9, 0.1, 0]],
        content={0: "длинное письмо про всё подряд", 1: "другое"})
    await _build_ann_index(monkeypatch, mod)
    await chunk_vectors.replace_event_chunks(ids[0], [[0, 0, 1], [0, 0.5, 1], [0, 1, 1]])
    await chunk_vectors.replace_event_chunks(ids[0], [[0, 0.2, 1], [1, 0.01, 0]])

    assert await chunk_vectors.chunk_ann_available() is True
    found = await fetch_candidates(ts_query="", acc_words=[], time_range=None,
                                   project=None, q_vec=[1.0, 0.0, 0.0], limit=15)
    got = [r[0] for r in found.rows]
    assert got.count(ids[0]) == 1, "событие задвоилось из-за кусков"
    best = next(r for r in found.rows if r[0] == ids[0])
    assert best.vec_sim == pytest.approx(0.99995, abs=1e-3)
    async with pg_db() as s:
        n = (await s.execute(sa_text(
            "SELECT COUNT(*) FROM event_chunk_embeddings WHERE event_id = :e"),
            {"e": ids[0]})).scalar_one()
    assert n == 2, "замена кусков оставила старые"


@pytest.mark.asyncio
async def test_triage_writes_chunks_only_for_long_events(pg_db, monkeypatch):
    from unittest.mock import AsyncMock

    from brain_triage import chunks
    from sqlalchemy import text as sa_text
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow
    from vera_shared.text_chunks import split_chunks

    if not await _apply_pgvector_migration():
        pytest.skip("расширение vector недоступно в этой сборке Postgres")
    await _apply_chunk_migration()
    now = utc_naive_now()
    long_text = "Абзац про аренду виллы. " * 400
    async with get_session() as s:
        evs = [EventRow(source="gmail", source_event_id=f"m{i}", content_text=t,
                        occurred_at=now, received_at=now)
               for i, t in enumerate(["коротко", long_text])]
        s.add_all(evs)
        await s.flush()
        short_id, long_id = evs[0].id, evs[1].id
    monkeypatch.setattr(chunks, "_embed_batch",
                        AsyncMock(side_effect=lambda t: [[0.1, 0.2, 0.3]] * len(t)))

    assert await chunks.embed_event_chunks(
        [(short_id, "коротко"), (long_id, long_text)]) == 1
    async with get_session() as s:
        rows = dict((await s.execute(sa_text(
            "SELECT event_id, COUNT(*) FROM event_chunk_embeddings GROUP BY event_id"
        ))).all())
    assert rows == {long_id: len(split_chunks(long_text))}

    # выжимку перезаписали короткой — куски снимаются
    assert await chunks.embed_event_chunks([(long_id, "теперь коротко")]) == 0
    async with get_session() as s:
        left = (await s.execute(sa_text(
            "SELECT COUNT(*) FROM event_chunk_embeddings"))).scalar_one()
    assert left == 0


@pytest.mark.asyncio
async def test_project_mode_ranks_by_query_words_and_flags_bot_authors(pg_db):
    """Проектная выборка применяет слова вопроса (раньше брала 200 свежих
    подряд), а автор-бот помечается колонкой is_bot для скоринга."""
    from brain_search.query_parse import ProjectScope
    from brain_search.retrieval import fetch_candidates
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow

    now = utc_naive_now()
    async with get_session() as s:
        for i, (sid, body, proj, meta) in enumerate([
            ("old-hit", "договор аренды помещения", "itstep", {}),
            ("new-miss", "свежее сообщение про погоду", "itstep", {}),
            ("other-proj", "договор аренды помещения", "veranda", {}),
            ("bot-hit", "договор аренды оплачен", "itstep",
             {"sender_username": "autopay_telebot"}),
        ]):
            s.add(EventRow(source="telegram", source_event_id=sid, content_text=body,
                           occurred_at=now - timedelta(days=10 - 3 * i), received_at=now,
                           triage_status="done", project=proj, metadata_=meta))
    found = await fetch_candidates(
        ts_query="аренды:*", acc_words=[], time_range=None,
        project=ProjectScope(name="itstep"), q_vec=None, limit=15)
    by_sid = {}
    async with get_session() as s:
        from sqlalchemy import select
        by_sid = {r.id: r.source_event_id
                  for r in (await s.execute(select(EventRow))).scalars().all()}
    got = {by_sid[r.id]: r for r in found.rows}
    assert found.mode.endswith("+fts")
    assert set(got) == {"old-hit", "bot-hit"}
    assert got["bot-hit"].is_bot is True and got["old-hit"].is_bot is False


@pytest.mark.asyncio
async def test_source_filter_limits_every_branch(pg_db):
    from brain_search.retrieval import fetch_candidates
    from vera_shared.db.engine import get_session
    from vera_shared.db.models import EventRow

    now = utc_naive_now()
    async with get_session() as s:
        for sid, src in (("t", "telegram"), ("g", "gmail")):
            s.add(EventRow(source=src, source_event_id=sid, content_text="оплата счёта",
                           occurred_at=now, received_at=now, triage_status="done"))
    found = await fetch_candidates(ts_query="оплата:*", acc_words=[], time_range=None,
                                   project=None, q_vec=None, limit=15, source="gmail")
    assert {r.source for r in found.rows} == {"gmail"}
