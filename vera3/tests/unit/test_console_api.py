"""API пульта поверх настоящих сервисов и SQLite: очередь, карточка, действия, заглушки."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from console_kit import client, console_app, seed_guard_hit, seed_tasks
from dashboard.console.sla import summarize
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_guards import OfficeGuardChangeRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.room import tasks

CARD = "/console/api/tasks/main/T-held"
NOW = datetime(2026, 12, 12, 12, 0)


@pytest.mark.asyncio
async def test_queue_has_stage_age_progress_holder_and_next_step(sqlite_db):
    await seed_tasks()
    async with client(console_app()) as c:
        work = (await c.get("/console/api/queue?tab=work")).json()
        mine = (await c.get("/console/api/queue?tab=me")).json()
        junk = (await c.get("/console/api/queue?tab=nonsense")).json()
    assert junk["tab"] == "work" and work["counts"] == {"work": 1, "me": 1, "done": 0}
    assert [i["task_id"] for i in work["items"]] == ["T-free"]
    held = mine["items"][0]
    assert held["state"] == "needs_owner" and held["holder"]["agent"] == "claude"
    assert held["asks_owner"] is True
    assert held["next_step"] == "прогнать браузер" and held["age_s"] is not None
    assert "abcdef123456" not in held["progress_text"]


@pytest.mark.asyncio
async def test_card_shows_events_questions_and_actions(sqlite_db):
    await seed_tasks()
    async with client(console_app()) as c:
        card = (await c.get(CARD)).json()
        missing = await c.get("/console/api/tasks/main/nope")
    assert missing.status_code == 404
    assert [(q["question"], q["status"]) for q in card["questions"]] == [
        ("Какой порт?", "answered"), ("Какой домен?", "open")]
    assert {"claimed", "progress", "question"} <= {e["kind"] for e in card["events"]}
    assert card["actions"] == ["continue", "snooze", "pause", "cancel"]
    assert "abcdef123456" not in str(card)


@pytest.mark.asyncio
async def test_owner_answers_pauses_and_cancels(sqlite_db):
    qid = await seed_tasks()
    async with client(console_app()) as c:
        assert (await c.post(f"{CARD}/answer", json={"qid": qid, "text": "my.zapleo.com"})
                ).json() == {"ok": True}
        assert (await c.post(f"{CARD}/actions/pause", json={"reason": "стоп"})).status_code == 200
        paused = (await c.get(CARD)).json()
        assert "resume" in paused["actions"]
        assert (await c.post(f"{CARD}/actions/resume", json={"reason": "go"})).status_code == 200
        free = "/console/api/tasks/main/T-free/actions"
        assert (await c.post(f"{free}/cancel", json={"reason": "дубль"})).status_code == 200
        done = (await c.get("/console/api/queue?tab=done")).json()
        card = (await c.get("/console/api/tasks/main/T-free")).json()
        again = await c.post(f"{free}/pause", json={"reason": "x"})
    assert [i["task_id"] for i in done["items"]] == ["T-free"]
    assert card["actions"] == [] and again.status_code == 409


@pytest.mark.asyncio
async def test_actions_are_validated_and_owner_only(sqlite_db):
    qid = await seed_tasks()
    async with client(console_app()) as c:
        assert (await c.post(f"{CARD}/actions/destroy", json={"reason": "x"})).status_code == 404
        assert (await c.post(f"{CARD}/actions/pause", json={"reason": ""})).status_code == 422
        assert (await c.post(f"{CARD}/actions/pause", json={"reason": "  "})).status_code == 422
        assert (await c.post(f"{CARD}/answer", json={"qid": qid + 99, "text": "x"})
                ).status_code == 404
        foreign = await c.post(f"{CARD}/actions/cancel", json={"reason": "x"},
                               headers={"origin": "https://evil.example"})
    assert foreign.status_code == 403
    async with client(console_app(), signed_in=False) as c:
        assert (await c.post(f"{CARD}/actions/cancel", json={"reason": "x"})).status_code == 401


@pytest.mark.asyncio
async def test_executors_show_live_leases_instances_and_pending_registry(sqlite_db):
    await seed_tasks()
    async with get_session() as s:
        s.add(RoomLeaseInstanceRow(instance_id="li_1", principal="claude", epoch=2,
                                   secret_sha256="0" * 64, label="acer"))
    async with client(console_app()) as c:
        view = (await c.get("/console/api/executors")).json()
    assert view["holders"][0]["tasks"] == ["T-held"]
    assert view["instances"][0]["label"] == "acer" and "secret" not in str(view)
    assert view["registry"] == {"available": False, "stage": "E1", "executors": []}


@pytest.mark.asyncio
async def test_guards_come_from_e7_policy_with_hits_and_enforce_refused(sqlite_db):
    await seed_guard_hit()
    async with client(console_app()) as c:
        view = (await c.get("/console/api/guards")).json()
        enforce = await c.post("/console/api/guards/money_and_secrets", json={
            "mode": "enforce", "reason": "пора", "expected_version": 1})
        unknown = await c.post("/console/api/guards/auth", json={
            "mode": "off", "reason": "r", "expected_version": 1})
    assert view["available"] is True and len(view["items"]) == 6
    assert {(g["guard_key"], g["mode"], g["enforceable"]) for g in view["items"]
            if g["enforceable"]} == {("task_janitor", "observe", True)}
    assert {g["mode"] for g in view["items"]} == {"observe"}
    assert view["hits"][0]["guard_key"] == "money_and_secrets"
    assert view["hits"][0]["task_id"] == "T-held" and view["hits"][0]["reason"]
    assert enforce.status_code == 422 and unknown.status_code == 404


@pytest.mark.asyncio
async def test_guard_change_history_rollback_and_version_conflict(sqlite_db):
    path = "/console/api/guards/protected_branch"
    async with client(console_app()) as c:
        assert (await c.post(path, json={"mode": "off", "reason": "мешает",
                                         "expected_version": 1})).status_code == 200
        stale = await c.post(path, json={"mode": "observe", "reason": "r", "expected_version": 1})
        bad = await c.post(path, json={"mode": "maybe", "reason": "r", "expected_version": 2})
        assert (await c.post(f"{path}/rollback", json={
            "to_version": 1, "reason": "назад", "expected_version": 2})).status_code == 200
        view = (await c.get("/console/api/guards")).json()
    assert stale.status_code == 409 and bad.status_code == 422
    guard = next(g for g in view["items"] if g["guard_key"] == "protected_branch")
    assert guard["mode"] == "observe" and guard["version"] == 3 and guard["changed_by"] == "owner"
    mine = [h for h in view["history"] if h["guard_key"] == "protected_branch"]
    assert [h["version"] for h in mine] == [3, 2, 1] and mine[0]["rollback_of"] == 1


@pytest.mark.asyncio
async def test_guard_writes_need_the_owner_and_same_origin(sqlite_db):
    path = "/console/api/guards/protected_branch"
    change = {"mode": "off", "reason": "r", "expected_version": 1}
    back = {"to_version": 1, "reason": "r", "expected_version": 1}
    evil = {"origin": "https://evil.example"}
    async with client(console_app(), signed_in=False) as c:
        anonymous = [(await c.post(path, json=change)).status_code,
                     (await c.post(f"{path}/rollback", json=back)).status_code]
    async with client(console_app()) as c:
        foreign = [(await c.post(path, json=change, headers=evil)).status_code,
                   (await c.post(f"{path}/rollback", json=back, headers=evil)).status_code]
        view = (await c.get("/console/api/guards")).json()
    assert anonymous == [401, 401] and foreign == [403, 403]
    guard = next(g for g in view["items"] if g["guard_key"] == "protected_branch")
    assert (guard["mode"], guard["version"]) == ("observe", 1) and view["history"][0]["version"] == 1


@pytest.mark.asyncio
async def test_rollback_cannot_switch_enforce_on(sqlite_db):
    path = "/console/api/guards/protected_branch"
    async with client(console_app()) as c:
        await c.get("/console/api/guards")
        async with get_session() as s:
            s.add(OfficeGuardChangeRow(guard_key="protected_branch", version=9, mode="enforce",
                                       prev_mode="observe", changed_by="planted", reason="r"))
            await s.commit()
        refused = await c.post(f"{path}/rollback", json={
            "to_version": 9, "reason": "r", "expected_version": 1})
        view = (await c.get("/console/api/guards")).json()
    assert refused.status_code == 422
    assert {(g["mode"], g["version"]) for g in view["items"]} == {("observe", 1)}


@pytest.mark.asyncio
async def test_sla_endpoint_counts_first_claims(sqlite_db):
    await seed_tasks()
    async with client(console_app()) as c:
        report = (await c.get("/console/api/sla?days=1")).json()
        assert (await c.get("/console/api/sla?days=0")).status_code == 422
    assert report["claimed"] == 2 and report["measured"] == "first_claim"


def test_summary_counts_misses_and_skips_fresh_unclaimed_tasks():
    ago = lambda seconds: NOW - timedelta(seconds=seconds)  # noqa: E731
    pairs = [(ago(100), ago(90)), (ago(100), ago(85)), (ago(2000), ago(1262)),
             (ago(60), None), (ago(5), None)]
    view = summarize(pairs, NOW, 7)
    assert (view.total, view.claimed, view.within) == (4, 3, 2)
    assert (view.share_pct, view.median_s, view.p95_s) == (50.0, 15.0, 738.0)
    empty = summarize([], NOW, 7)
    assert empty.share_pct is None and empty.median_s is None


@pytest.mark.asyncio
async def test_queue_and_card_carry_the_janitor_verdict(sqlite_db):
    from vera_shared.office.janitor import repository as janitor_repo
    from vera_shared.office.janitor.rules import RETURN_TO_POOL, Verdict

    await seed_tasks()
    async with get_session() as s:
        await janitor_repo.insert_hit(s, "main", "T-free", Verdict(
            RETURN_TO_POOL, "держатель codex пропал: аренда истекла 7 ч назад", "pool:1:x"),
            mode="observe", applied=False)
    async with client(console_app()) as c:
        work = (await c.get("/console/api/queue?tab=work")).json()
        card = (await c.get("/console/api/tasks/main/T-free")).json()
        held = (await c.get(CARD)).json()
    note = work["items"][0]["janitor"]
    assert (note["verdict"], note["verdict_label"], note["applied"]) == (
        "janitor_return_to_pool", "возврат в пул", False)
    assert "codex" in note["reason"] and card["item"]["janitor"] == note
    assert held["item"]["janitor"] is None


@pytest.mark.asyncio
async def test_owner_closes_obsolete_question_without_answer(sqlite_db):
    qid = await seed_tasks()
    request = {"qid": qid, "reason": "Resolved outside the console", "expected_fencing_token": 1}
    url = f"{CARD}/close-question"
    async with client(console_app()) as c:
        assert (await c.get(CARD)).json()["question_close_version"] is None
        assert (await c.post(url, json=request)).status_code == 409
        await tasks.release(room="main", task_id="T-held", agent="claude", fencing_token=1,
                            status="blocked")
        assert (await c.get(CARD)).json()["question_close_version"] == 1
        assert (await c.post(url, json={**request, "expected_fencing_token": 2})).status_code == 409
        assert (await c.post(url, json=request, headers={"Origin": "https://wrong.invalid"})).status_code == 403
        for _ in range(2):
            assert (await c.post(url, json=request)).json() == {"ok": True}
        card = (await c.get(CARD)).json()
        q = next(q for q in card["questions"] if q["qid"] == qid)
        assert q["status"] == "withdrawn" and not q["answers"]
        assert len([e for e in card["events"] if e["kind"] == "question_closed"]) == 1


@pytest.mark.asyncio
async def test_owner_recovers_and_starts_a_task_through_the_console(sqlite_db, monkeypatch):
    """R3: кнопки `recover` и `start` старой страницы живут в пульте и зовут те же функции."""
    from unittest.mock import AsyncMock

    from dashboard.console import actions

    await seed_tasks()
    recover, start = AsyncMock(), AsyncMock()
    monkeypatch.setattr(actions, "owner_recover", recover)
    monkeypatch.setattr(actions, "owner_start", start)
    rec = {"expected_fencing_token": 1, "stop_source": "run stopped", "effects": "none",
           "residual_risk_ack": True, "run_ref": "run-1"}
    async with client(console_app()) as c:
        assert (await c.post(f"{CARD}/recover", json=rec)).json() == {"ok": True}
        assert (await c.post(f"{CARD}/start", json={"expected_fencing_token": 2, "status": "open",
                                                    "clear_wait": True, "auto_pickup": "on",
                                                    "reason": "go"})).json() == {"ok": True}
    recover.assert_awaited_once_with("main", "T-held", 1, stop_source="run stopped", effects="none",
                                     residual_risk_ack=True, run_ref="run-1", stop_ref=None)
    start.assert_awaited_once_with("main", "T-held", 2, status="open", clear_wait=True,
                                   auto_pickup="on", reason="go")


@pytest.mark.asyncio
async def test_recover_and_start_are_validated_owner_only_and_same_origin(sqlite_db, monkeypatch):
    from unittest.mock import AsyncMock

    from dashboard.console import actions
    from vera_shared.room.tasks import StaleLease, TaskNotFound

    await seed_tasks()
    recover, start = AsyncMock(), AsyncMock()
    monkeypatch.setattr(actions, "owner_recover", recover)
    monkeypatch.setattr(actions, "owner_start", start)
    rec = {"expected_fencing_token": 1, "stop_source": "s", "effects": "e"}
    async with client(console_app()) as c:
        assert (await c.post(f"{CARD}/recover", json={"effects": "e"})).status_code == 422
        assert (await c.post(f"{CARD}/start", json={"expected_fencing_token": 1,
                                                    "status": "done"})).status_code == 422
        assert (await c.post(f"{CARD}/start", json={"expected_fencing_token": 1,
                                                    "auto_pickup": "x"})).status_code == 422
        for url, body in ((f"{CARD}/recover", rec), (f"{CARD}/start", {"expected_fencing_token": 1})):
            assert (await c.post(url, json=body,
                                 headers={"origin": "https://evil.example"})).status_code == 403
        recover.side_effect = StaleLease("устарел токен")
        assert (await c.post(f"{CARD}/recover", json=rec)).status_code == 409
        start.side_effect = TaskNotFound("main", "T-held")
        assert (await c.post(f"{CARD}/start", json={"expected_fencing_token": 1})).status_code == 404
        start.side_effect = ValueError("unresolved_question")
        assert (await c.post(f"{CARD}/start", json={"expected_fencing_token": 1})).status_code == 422
        assert (await c.post("/console/api/tasks/main/nope/recover", json=rec)).status_code == 404
    async with client(console_app(), signed_in=False) as c:
        assert (await c.post(f"{CARD}/recover", json=rec)).status_code == 401
        assert (await c.post(f"{CARD}/start", json={"expected_fencing_token": 1})).status_code == 401
