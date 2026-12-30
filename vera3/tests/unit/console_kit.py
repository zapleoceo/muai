"""Общее для тестов пульта: куки, приложение без lifespan, задачи, срабатывание ограничителя."""
from __future__ import annotations

import json
import re
from datetime import datetime

import httpx
from dashboard import closed_sessions
from dashboard.console import office_telemetry, session
from dashboard.console.headers import SecurityHeaders
from dashboard.console.mount import mount_console
from fastapi import FastAPI
from question_kit import for_the_owner
from starlette.responses import Response
from vera_shared.db import models_office_guards  # noqa: F401
from vera_shared.office.policy.action import GuardAction, GuardFacts
from vera_shared.office.policy.service import check_action
from vera_shared.room import questions, task_progress, tasks

BASE = "http://testserver"
# On a loaded CI machine 3 s are not always enough even for SQLite, then a page answers 503.
closed_sessions.CHECK_TIMEOUT_S = 60


def console_app() -> FastAPI:
    """Как новый процесс Пульта: снимок телеметрии от прежнего приложения не виден."""
    office_telemetry.snapshots.clear()
    app = FastAPI()
    mount_console(app)
    app.add_middleware(SecurityHeaders)  # как в `dashboard.app`
    return app


def console_token(login_at: int | None = None) -> str:
    response = Response()
    session.set_session(response, login_at=login_at)
    return response.headers["set-cookie"].split(";")[0].split("=", 1)[1]


async def _tell_failure(response: httpx.Response) -> None:
    """Код отказа попадает в вывод упавшего теста: `KeyError` причину не называет.

    Тело не печатается: журнал CI открыт. Из него берётся только `error_code`, похожий на код."""
    if response.status_code < 400:
        return
    try:
        found = json.loads(await response.aread())
    except ValueError:
        found = None
    code = found.get("error_code") if isinstance(found, dict) else None
    known = code if isinstance(code, str) and re.fullmatch(r"[a-z][a-z_]{0,39}", code) else "unknown"
    print(f"{response.request.method} {response.request.url.path}: {response.status_code} {known}")


def client(app: FastAPI, *, signed_in: bool = True) -> httpx.AsyncClient:
    cookies = {session.CONSOLE_COOKIE: console_token()} if signed_in else {}
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE,
                             headers={"origin": BASE}, cookies=cookies,
                             event_hooks={"response": [_tell_failure]})


async def seed_tasks(now: datetime | None = None) -> int:
    """Одна взятая задача с вопросом и прогрессом, одна свободная. Возвращает qid."""
    held = await tasks.claim(room="main", task_id="T-held", agent="claude", lease_seconds=900,
                             session="s-1", title="Выкатить пульт")
    token = held["fencing_token"]
    await task_progress.progress(room="main", task_id="T-held", agent="claude",
                                 fencing_token=token, result="собран API, token=abcdef123456")
    await tasks.update(room="main", task_id="T-held", agent="claude", fencing_token=token,
                       next_action="прогнать браузер")
    earlier = await questions.ask(room="main", task_id="T-held", agent="claude",
                                  fencing_token=token, question="Какой порт?")
    await questions.answer(room="main", task_id="T-held", qid=earlier["qid"], text="8080")
    asked = await questions.ask(room="main", task_id="T-held", agent="claude",
                                fencing_token=token, question="Какой домен?")
    await for_the_owner()
    await tasks.claim(room="main", task_id="T-free", agent="codex", lease_seconds=60,
                      title="Свободная <b>задача</b>")
    free = await tasks.release(room="main", task_id="T-free", agent="codex", fencing_token=1,
                               status="open")
    assert free["lease_holder"] is None
    return asked["qid"]


async def seed_guard_hit() -> None:
    """Чтение секрета по задаче T-held: «Секреты» в observe пишет «сработал бы»."""
    await check_action(GuardAction(kind="secret_read", actor="codex", room="main", task_id="T-held",
                                   facts=GuardFacts(project="Vera")))
