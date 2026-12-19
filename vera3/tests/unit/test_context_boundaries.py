"""V1 не ослабляет действующие границы: паритет видимости поиска, аккаунт недавнего,
каналы Финансов для кандидатов к транзакции. Синтетика, без реальных данных."""
from __future__ import annotations

import contextlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from brain_search.context import tx_repo
from brain_search.retrieval_filters import project_clause, semantic_filter
from sqlalchemy import text
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow

T0 = datetime(2026, 12, 1, 12, 0)

#: (id, source, nature, status) — каждый класс, который поиск отбрасывал до V1.
CASES = [(1, "telegram", None, "done"), (2, "telegram", "world_event", "done"),
         (3, "telegram", "conversation_with_me", "done"), (4, "telegram", "my_intent", "done"),
         (5, "vera_chat", None, "done"), (6, "telegram", None, "hidden"),
         (7, "voice", "conversation_with_me", "done"), (8, "voice", "my_intent", "done"),
         (9, "voice", "conversation_with_me", "hidden")]

OLD_WORLD = ("(nature IS NULL OR nature <> 'conversation_with_me') AND source <> 'vera_chat' "
             "AND triage_status <> 'hidden'")
OLD_PROJECT = ("(nature IS NULL OR nature NOT IN ('conversation_with_me', 'my_intent')) "
               "AND source <> 'vera_chat' AND triage_status <> 'hidden' AND project = 'personal'")


@dataclass(frozen=True)
class Project:
    name: str = "personal"


async def _seed() -> None:
    async with get_session() as s:
        s.add_all([EventRow(id=i, source=src, source_event_id=str(i), account="a", nature=nat,
                            project="personal", content_text="x", triage_status=st,
                            occurred_at=T0 - timedelta(days=10), metadata_={})
                   for i, src, nat, st in CASES])
        await s.commit()


async def _ids(where: str, params: dict[str, Any] | None = None) -> set[int]:
    async with get_session() as s:
        rows = await s.execute(text(f"SELECT id FROM events WHERE {where}"), params or {})
        return {r[0] for r in rows}


@pytest.mark.asyncio
async def test_search_visibility_adds_only_voice_conversations(sqlite_db):
    await _seed()
    where, params = semantic_filter(None, None)
    assert await _ids(where, params) - await _ids(OLD_WORLD) == {7}
    assert await _ids(OLD_WORLD) <= await _ids(where, params)


@pytest.mark.asyncio
async def test_project_visibility_keeps_my_intent_excluded(sqlite_db):
    await _seed()
    where, params = project_clause(Project(), None)
    new, old = await _ids(where, params), await _ids(OLD_PROJECT)
    assert new - old == {7}
    assert old <= new and 4 not in new and 8 not in new


class _Session:
    def __init__(self) -> None:
        self.sql, self.params = "", {}

    def begin_nested(self) -> Any:
        return contextlib.nullcontext()

    async def execute(self, sql: Any, params: dict[str, Any]) -> list[Any]:
        self.sql, self.params = str(sql), params
        return []


@pytest.mark.asyncio
async def test_transaction_rows_use_finance_channels(monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","me@x"],["telegram","main"]]')
    s = _Session()
    await tx_repo.rows_with_amount(s, Decimal("10"), T0, T0)  # type: ignore[arg-type]
    assert "project = :project" in s.sql and s.params["project"] == "personal"
    pairs = {(s.params[f"s{i}"], s.params[f"a{i}"]) for i in range(2)}
    assert pairs == {("gmail", "me@x"), ("telegram", "main")}


@pytest.mark.asyncio
async def test_transaction_rows_empty_without_finance_channels(monkeypatch):
    monkeypatch.delenv("VERA_FINANCE_SOURCES", raising=False)
    s = _Session()
    assert await tx_repo.rows_with_amount(s, Decimal("10"), T0, T0) == []  # type: ignore[arg-type]
    assert s.sql == ""
