"""«Люди» и «Дубли» раздела «Вера»: граф, карточка, слияние с откатом, очередь пар. Данные синтетические."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from console_kit import client, console_app
from dashboard.console.vera import duplicates, people_edit
from dashboard.console.vera.gate import PREFIX
from dashboard.duplicates_repo import QueueItem
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from vera_shared.db.engine import get_session
from vera_shared.db.models_graph import EntityRow, MergeSuggestionRow
from vera_shared.graph import merge_outside, repo, unmerge
from vera_shared.graph.avatars import upsert_avatar
from vera_shared.graph.suggestions import propose_merge
from wiki_kit import add_facts

pytestmark = pytest.mark.asyncio


async def _person(name: str, ident: str) -> int:
    return await repo.upsert_entity(type="person", name=name, source="telegram", identifier=f"user:{ident}")


async def _pair() -> tuple[int, int, int]:
    a, b, c = await _person("Anna Test", "1"), await _person("Anna T.", "2"), await _person("Boris Test", "3")
    for subject, other in ((a, c), (b, c)):
        await repo.upsert_relationship(subject_entity_id=subject, object_entity_id=other,
                                       predicate="works_with", confidence=0.8)
    return a, b, c


async def test_people_graph_card_search_and_avatar(sqlite_db):
    a, _, c = await _pair()
    await upsert_avatar(a, image=b"synthetic-photo", mime="image/png")
    async with client(console_app()) as owner:
        graph = (await owner.get(f"{PREFIX}/people/graph", params={"min_degree": 1})).json()
        assert {n["id"] for n in graph["nodes"]} >= {a, c} and graph["predicates"]
        avatar_flags = {n["id"]: n["has_avatar"] for n in graph["nodes"]}
        assert avatar_flags[a] and not avatar_flags[c]
        photo = await owner.get(f"{PREFIX}/people/{a}/avatar")
        assert photo.headers["content-type"] == "image/png"
        assert photo.headers["cache-control"] == "no-store"
        assert photo.content == b"synthetic-photo"
        focused = (await owner.get(f"{PREFIX}/people/graph", params={"q": "Boris"})).json()
        assert focused["focus_id"] == c
        found = (await owner.get(f"{PREFIX}/people/search", params={"q": "Anna", "exclude": a})).json()
        assert [p["id"] for p in found["people"]] and a not in [p["id"] for p in found["people"]]
        card = (await owner.get(f"{PREFIX}/people/{a}", params={"all": "true"})).json()
        assert card["connections"] and "owner_id" in card
        assert (await owner.get(f"{PREFIX}/people/{a}/events")).json()["events"] == []
        avatar = await owner.get(f"{PREFIX}/people/{c}/avatar")
        assert avatar.status_code == 200 and avatar.headers["content-type"].startswith("image/svg")


async def test_merge_preview_apply_and_undo(sqlite_db):
    a, b, _ = await _pair()
    async with client(console_app()) as owner:
        owner.base_url = "https://testserver"
        owner.headers["origin"] = "https://testserver"
        same = await owner.post(f"{PREFIX}/people/merge/preview", json={"a": a, "b": a})
        assert same.status_code == 409
        preview = (await owner.post(f"{PREFIX}/people/merge/preview", json={"a": a, "b": b})).json()
        assert preview["keep"]["id"] in (a, b) and "counts" in preview
        async with get_session() as s:  # предпросмотр ничего не пишет
            assert len((await s.execute(select(EntityRow.id))).all()) == 3
        applied = (await owner.post(f"{PREFIX}/people/merge/apply",
                                    json={"keep_id": a, "drop_id": b})).json()
        assert applied["ok"] and applied["audit_ids"]
        async with get_session() as s:
            assert len((await s.execute(select(EntityRow.id))).all()) == 2
        with patch.object(people_edit, "undo_entry", AsyncMock()) as run:
            other = await owner.post(f"{PREFIX}/people/undo", json={"audit_ids": [applied["audit_ids"][0] + 1]})
            assert other.status_code == 409
            run.assert_not_awaited()
        back = await owner.post(f"{PREFIX}/people/undo", json={"audit_ids": applied["audit_ids"]})
        assert "people_edit" not in owner.cookies
        assert back.status_code == 200 and back.json()["undone"] == applied["audit_ids"]
        async with get_session() as s:
            assert len((await s.execute(select(EntityRow.id))).all()) == 3
        again = await owner.post(f"{PREFIX}/people/merge/apply", json={"keep_id": a, "drop_id": 999})
        assert again.status_code == 409


async def test_only_the_latest_unexpired_edit_can_be_undone(sqlite_db):
    body = {"entity_a": 1, "entity_b": 2, "predicate": "x", "rel_ids": [7]}
    url = f"{PREFIX}/people/undo"
    async with client(console_app()) as owner:
        owner.base_url = "https://testserver"
        owner.headers["origin"] = "https://testserver"
        with patch.object(people_edit, "break_role", AsyncMock(side_effect=[[3], [4]])):
            for _ in range(2):
                assert (await owner.post(f"{PREFIX}/people/connection/break", json=body)).status_code == 200
        with patch.object(people_edit, "undo_entry", AsyncMock()) as undo:
            assert (await owner.post(url, json={"audit_ids": [3]})).status_code == 409
            with patch("dashboard.people_undo.time") as clock:
                clock.time.return_value = time.time() + 301
                assert (await owner.post(url, json={"audit_ids": [4]})).status_code == 409
            undo.assert_not_awaited()
            assert (await owner.post(url, json={"audit_ids": [4]})).status_code == 200
            assert (await owner.post(url, json={"audit_ids": [4]})).status_code == 409
            undo.assert_awaited_once()


async def test_move_and_connection_edits_report_refusals(sqlite_db):
    a, b, c = await _pair()
    async with client(console_app()) as owner:
        move = await owner.post(f"{PREFIX}/people/move/preview", json={"from_id": a, "to_id": b})
        assert move.status_code == 200 and move.json()["relationships"] == []
        assert (await owner.post(f"{PREFIX}/people/move/preview", json={"from_id": a, "to_id": a})).status_code == 409
        assert (await owner.post(f"{PREFIX}/people/move/apply",
                                 json={"from_id": a, "to_id": a, "rel_ids": [1]})).status_code == 409
        role = await owner.post(f"{PREFIX}/people/connection/set", json={"entity_a": a, "entity_b": c, "role": "друг"})
        assert role.status_code in (200, 409)
        for path, body in (("break", {"entity_a": a, "entity_b": c, "predicate": "x", "rel_ids": [999]}),
                           ("reject", {"entity_a": a, "entity_b": 999})):
            assert (await owner.post(f"{PREFIX}/people/connection/{path}", json=body)).status_code in (200, 409)
        bad = await owner.post(f"{PREFIX}/people/undo", json={"audit_ids": [424242]})
        assert bad.status_code == 409


async def test_recluster_and_analysis_run_once_at_a_time(sqlite_db):
    gate = asyncio.Event()

    async def slow() -> dict:
        await gate.wait()
        return {}

    async with client(console_app()) as owner:
        with patch.object(people_edit, "recompute_clusters", slow):
            first = (await owner.post(f"{PREFIX}/people/recluster")).json()
            second = (await owner.post(f"{PREFIX}/people/recluster")).json()
            assert first["started"] is True and second["started"] is False
            gate.set()
            await asyncio.sleep(0.05)
            assert people_edit._recluster["running"] is False
        with patch.object(duplicates, "run_identity_analysis", slow):
            gate.clear()
            first = (await owner.post(f"{PREFIX}/duplicates/analyze")).json()
            second = (await owner.post(f"{PREFIX}/duplicates/analyze")).json()
            assert first["started"] is True and second["started"] is False
            assert (await owner.get(f"{PREFIX}/duplicates")).json()["analysis_running"] is True
            gate.set()
            await asyncio.sleep(0.05)
            assert duplicates._analysis["running"] is False


async def test_duplicates_queue_pair_merge_and_reject(sqlite_db):
    a, b, c = await _pair()
    item = QueueItem(a, b, "Одинаковый @username", "username")
    async with client(console_app()) as owner:
        with patch.object(duplicates, "load_queue", AsyncMock(return_value=[item])):
            queue = (await owner.get(f"{PREFIX}/duplicates")).json()
        assert [i["kind"] for i in queue["items"]] == ["username"]
        pair = (await owner.get(f"{PREFIX}/duplicates/pair", params={"a": a, "b": b})).json()
        assert len(pair["people"]) == 2 and pair["keep"] in (a, b)
        swapped = (await owner.get(f"{PREFIX}/duplicates/pair", params={"a": a, "b": b, "keep": b})).json()
        assert swapped["keep"] == b
        assert (await owner.post(f"{PREFIX}/duplicates/merge", json={"a": a, "b": b})).status_code == 422
        merged = await owner.post(f"{PREFIX}/duplicates/merge", json={"a": a, "b": b, "keep": a})
        assert merged.status_code == 200 and merged.json()["audit_ids"]
        assert (await owner.post(f"{PREFIX}/duplicates/reject", json={"a": a, "b": c})).status_code == 200
        gone = await owner.post(f"{PREFIX}/duplicates/merge", json={"a": a, "b": 777, "keep": a})
        assert gone.status_code == 409


async def test_suggestion_decision_is_made_once_and_never_overwritten(sqlite_db):
    a, b, c = await _pair()
    await propose_merge(a, b, confidence=0.9, reason="похожи")
    await propose_merge(a, c, confidence=0.9, reason="похожи")
    async with get_session() as s:
        ids = [r[0] for r in (await s.execute(select(MergeSuggestionRow.id).order_by(MergeSuggestionRow.id))).all()]
    async with client(console_app()) as owner:
        body = {"a": a, "b": b, "suggestion_id": ids[0]}
        assert (await owner.post(f"{PREFIX}/duplicates/reject", json=body)).status_code == 200
        again = await owner.post(f"{PREFIX}/duplicates/merge", json={**body, "keep": a})
        assert again.status_code == 409  # решение «разные» не перезаписывается слиянием
        assert (await owner.post(f"{PREFIX}/duplicates/reject", json=body)).status_code == 409
        failed = await owner.post(f"{PREFIX}/duplicates/merge",
                                  json={"a": a, "b": 888, "keep": a, "suggestion_id": ids[1]})
        assert failed.status_code == 409
        async with get_session() as s:  # неудачное слияние возвращает предложение в очередь
            status = (await s.execute(select(MergeSuggestionRow.status).where(
                MergeSuggestionRow.id == ids[1]))).scalar_one()
            first = (await s.execute(select(MergeSuggestionRow.status).where(
                MergeSuggestionRow.id == ids[0]))).scalar_one()
        assert status == "pending" and first == "rejected"


async def test_the_console_names_the_reason_when_facts_prevent_a_merge(sqlite_db):
    a, b, _ = await _pair()
    await add_facts((a, "e1", "[]"), (b, "e1", "[]"))
    async with client(console_app()) as owner:
        answers = [await owner.get(f"{PREFIX}/duplicates/pair", params={"a": a, "b": b}),
                   await owner.post(f"{PREFIX}/duplicates/merge", json={"a": a, "b": b, "keep": a}),
                   await owner.post(f"{PREFIX}/people/merge/preview", json={"a": a, "b": b}),
                   await owner.post(f"{PREFIX}/people/merge/apply", json={"keep_id": a, "drop_id": b})]
    for answer in answers:
        assert answer.status_code == 409 and "один и тот же факт" in answer.json()["detail"]


async def test_the_merge_preview_names_everything_that_moves():
    """Ключ без подписи пропал бы из предпросмотра, и он сказал бы «ничего, кроме карточки»."""
    script = (Path(people_edit.__file__).parents[1] / "static/js/views/vera-merge.js").read_text(encoding="utf-8")
    moving = {t for t in unmerge._TABLES if not t.startswith("pair_role_")} | {*merge_outside._LINKS, "knowledge_facts"}
    assert [t for t in sorted(moving) if f"{t}_moved:" not in script] == []


async def test_a_database_failure_leaves_the_pair_in_the_queue_for_another_try(sqlite_db):
    a, b, _ = await _pair()
    await propose_merge(a, b, confidence=0.9, reason="похожи")
    async with get_session() as s:
        ident = (await s.execute(select(MergeSuggestionRow.id))).scalar_one()
    body = {"a": a, "b": b, "keep": a, "suggestion_id": ident}
    async with client(console_app()) as owner:
        timeout = OperationalError("SELECT", {}, TimeoutError("lock timeout"))
        with patch.object(duplicates, "apply_merge", AsyncMock(side_effect=timeout)):
            failed = await owner.post(f"{PREFIX}/duplicates/merge", json=body)
        assert failed.status_code == 503 and "попробуйте ещё раз" in failed.json()["detail"]
        async with get_session() as s:
            assert (await s.get(MergeSuggestionRow, ident)).status == "pending"
        assert (await owner.post(f"{PREFIX}/duplicates/merge", json=body)).status_code == 200
    async with get_session() as s:
        assert await s.get(MergeSuggestionRow, ident) is None
