"""The owner desktop reads one masked list, not full task cards."""
from __future__ import annotations

import pytest
from console_kit import client, console_app, seed_tasks
from question_kit import for_the_owner
from sqlalchemy import event
from vera_shared.room import questions, tasks

URL = "/console/api/desktop/questions"
pytestmark = pytest.mark.asyncio


async def ask(n: int) -> None:
    room, task_id = "main", f"synthetic-home-{n}"
    token = (await tasks.claim(room=room, task_id=task_id, agent="codex", lease_seconds=900,
                               title=f"Test {n}"))["fencing_token"]
    await questions.ask(room=room, task_id=task_id, agent="codex", fencing_token=token,
                        question=f"Question {n}, token=abcdef123456")


async def test_question_list_matches_old_projection_with_constant_query_count(sqlite_db, monkeypatch):
    # Asking more questions advances the journal. Compare two full reads at different sizes.
    monkeypatch.setattr("dashboard.tasks_service._board._ttl", 0)
    await seed_tasks()

    async def count():
        calls = []

        def capture(connection, cursor, statement, parameters, context, many):
            calls.append(statement)

        async with sqlite_db() as db:
            engine = db.get_bind()
        event.listen(engine, "before_cursor_execute", capture)
        try:
            async with client(console_app()) as api:
                response = await api.get(URL)
        finally:
            event.remove(engine, "before_cursor_execute", capture)
        assert response.status_code == 200
        return response.json()["items"], len(calls)

    await count()  # warm process-level caches
    small, n = await count()
    assert len(small) == 1
    for i in range(11):
        await ask(i)
    await for_the_owner()
    # This open question is still with the agent/PM, not with the owner.
    await ask(99)
    found, large = await count()
    assert large == n
    assert len(found) == 12
    assert "abcdef123456" not in str(found)
    assert all(set(row) == {"room", "task_id", "title", "qid", "asked_by", "question", "asked_at"}
               for row in found)
    async with client(console_app()) as api:
        board = (await api.get("/console/api/queue/board")).json()
        expected = []
        for item in board["items"]:
            if item["asks_owner"]:
                card = (await api.get(f"/console/api/tasks/{item['room']}/{item['task_id']}")).json()
                expected.extend({"room": item["room"], "task_id": item["task_id"], "title": item["title"],
                                 **{k: q[k] for k in ("qid", "asked_by", "question", "asked_at")}}
                                for q in card["questions"] if q["status"] == "open")
        assert found == expected
        first = found[0]
        reply = await api.post(f"/console/api/tasks/{first['room']}/{first['task_id']}/answer",
                               json={"qid": first["qid"], "text": "Synthetic answer"})
        assert reply.status_code == 200
        assert first["qid"] not in {q["qid"] for q in (await api.get(URL)).json()["items"]}
    async with client(console_app(), signed_in=False) as api:
        assert (await api.get(URL)).status_code == 401
