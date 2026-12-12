"""Общее для тестов пульта: куки, приложение без lifespan, фейк стора ограничителей, задачи."""
from __future__ import annotations

from datetime import datetime

import httpx
from dashboard.console import deps, session
from dashboard.console.contracts import Guard, GuardChange, GuardMode, GuardsView
from dashboard.console.mount import mount_console
from dashboard.console.ports import GuardConflict
from fastapi import FastAPI
from starlette.responses import Response
from vera_shared.room import questions, task_progress, tasks
from vera_shared.timeutil import utc_naive_now

BASE = "http://testserver"


class FakeGuardStore:
    """Стор в памяти с версиями: то, что на E7 будет делать `office_guards`."""

    def __init__(self) -> None:
        self.history = [GuardChange(
            guard_key="sla_watch", version=1, mode="observe", prev_mode=None,
            changed_by="system", reason="старт", rollback_of=None, at=utc_naive_now())]

    def _current(self, key: str) -> GuardChange:
        return [c for c in self.history if c.guard_key == key][-1]

    def _push(self, key: str, mode: GuardMode, reason: str, expected: int,
              rollback_of: int | None = None) -> None:
        current = self._current(key)
        if current.version != expected:
            raise GuardConflict("версия устарела")
        self.history.append(GuardChange(
            guard_key=key, version=expected + 1, mode=mode, prev_mode=current.mode,
            changed_by="owner", reason=reason, rollback_of=rollback_of, at=utc_naive_now()))

    async def view(self) -> GuardsView:
        last = {c.guard_key: c for c in self.history}
        items = [Guard(guard_key=c.guard_key, title="Сторож SLA", why="захват дольше 15 с",
                       mode=c.mode, version=c.version, changed_by=c.changed_by,
                       reason=c.reason, updated_at=c.at) for c in last.values()]
        return GuardsView(available=True, items=items, history=self.history[::-1])

    async def set_mode(self, key: str, mode: GuardMode, *, reason: str,
                       expected_version: int) -> None:
        self._push(key, mode, reason, expected_version)

    async def rollback(self, key: str, to_version: int, *, reason: str,
                       expected_version: int) -> None:
        old = next(c for c in self.history if c.guard_key == key and c.version == to_version)
        self._push(key, old.mode, reason, expected_version, to_version)


def console_app(guards: FakeGuardStore | None = None) -> FastAPI:
    app = FastAPI()
    mount_console(app)
    if guards is not None:
        app.dependency_overrides[deps.guard_store] = lambda: guards
    return app


def console_token(login_at: int | None = None) -> str:
    response = Response()
    session.set_session(response, login_at=login_at)
    return response.headers["set-cookie"].split(";")[0].split("=", 1)[1]


def client(app: FastAPI, *, signed_in: bool = True) -> httpx.AsyncClient:
    cookies = {session.CONSOLE_COOKIE: console_token()} if signed_in else {}
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE,
                             headers={"origin": BASE}, cookies=cookies)


async def seed_tasks(now: datetime | None = None) -> int:
    """Одна взятая задача с вопросом и прогрессом, одна свободная. Возвращает qid."""
    held = await tasks.claim(room="main", task_id="T-held", agent="claude", lease_seconds=900,
                             session="s-1", title="Выкатить пульт")
    token = held["fencing_token"]
    await task_progress.progress(room="main", task_id="T-held", agent="claude",
                                 fencing_token=token, result="собран API, token=abcdef123456")
    await tasks.update(room="main", task_id="T-held", agent="claude", fencing_token=token,
                       next_action="прогнать браузер")
    asked = await questions.ask(room="main", task_id="T-held", agent="claude",
                                fencing_token=token, question="Какой домен?")
    await tasks.claim(room="main", task_id="T-free", agent="codex", lease_seconds=60,
                      title="Свободная <b>задача</b>")
    free = await tasks.release(room="main", task_id="T-free", agent="codex", fencing_token=1,
                               status="open")
    assert free["lease_holder"] is None
    return asked["qid"]
