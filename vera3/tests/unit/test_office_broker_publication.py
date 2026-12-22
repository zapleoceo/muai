"""What leaves Office with a finished broker run: neutral public text, the PR and its lookup,
the release request, and a completed outcome that survives failures up to the release."""
from __future__ import annotations

import asyncio

import httpx
import pytest
from sqlalchemy import select
from test_office_broker_executor import (  # noqa: F401
    PRINCIPAL,
    FakeBroker,
    _offered,
    _ready,
    _row,
    env,
)
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.office.executors import broker_pr, broker_release, broker_runs
from vera_shared.office.executors.broker_pr import PullRequest
from vera_shared.office.executors.broker_public import (
    public_ref,
    publish_message,
    pull_request_body,
)

pytestmark = pytest.mark.asyncio
SHA = "b" * 40
BRANCH = "office/office/run-101"
PR_URL = "https://github.com/o/r/pull/7"
OWNER = "claude-duet"
PUBLISHED = {"project_key": "vera3", "branch": "office/vera3/run-5"}


@pytest.fixture
def opened(monkeypatch) -> list[tuple]:
    seen: list[tuple] = []

    async def fake_open(published, base, task_id):
        seen.append((published["branch"], base, task_id))
        return PullRequest(PR_URL)

    monkeypatch.setattr(broker_runs, "open_pull_request", fake_open)
    return seen


async def _completed(db, **published) -> tuple:
    broker = FakeBroker()
    ex = await _ready(db, broker)
    await _offered(db, ex)
    broker.emit(101, "workspace.ready", project_key="office", head_sha="a" * 40, branch="main")
    broker.emit(101, "workspace.published", **{
        "project_key": "office", "branch": BRANCH, "head_sha": SHA, "files": 1, **published})
    broker.emit(101, "run.completed", final_text="done")
    return ex, broker


async def _task(db) -> RoomTaskRow:
    return await _row(db, RoomTaskRow, ("main", "t1"))


async def _requests(db) -> list[RoomMessageRow]:
    async with db() as s:
        return list((await s.execute(select(RoomMessageRow).where(
            RoomMessageRow.message_id.startswith("office-release:")))).scalars())


async def _owner_online(monkeypatch) -> None:
    from vera_shared.room.lease_instances import register_instance

    monkeypatch.setenv(broker_release.OWNER_ENV, OWNER)
    await register_instance(principal=OWNER, label="Release", session="release-1",
                            client_info={"executor_model": "claude-sonnet-5-5"})


async def test_only_generated_ids_become_public() -> None:
    generated = "vb-fef24875-d1d9-4399-9014-d26e5963ea57"
    assert public_ref(generated) == generated and public_ref("vera-inbox-42") == "vera-inbox-42"
    for chosen in ("ivan-petrov-salary", "ivanov-123", "Договор с банком", "vera-inbox-42\n"):
        ref = public_ref(chosen)
        assert ref.startswith("ref-") and len(ref) == 16 and ref == public_ref(chosen)
        assert chosen not in publish_message(chosen) + pull_request_body(chosen)


async def test_commit_message_carries_no_card_text(sqlite_db, env) -> None:  # noqa: F811
    from office_e4_synthetic import open_task, router
    from vera_shared.office.dispatch import live

    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await open_task(sqlite_db, "t1")
    async with sqlite_db() as s:
        row = await s.get(RoomTaskRow, ("main", "t1"))
        row.title, row.next_action, row.note = "Поправить подпись", "Заменить текст", "Личное"
        await s.commit()
    assert await live.offer_due(router(), "main", "t1") == 1
    await ex.tick()
    (req,) = broker.submitted
    assert all(text in req.prompt for text in ("Поправить подпись", "Заменить текст", "Личное"))
    assert req.publish_message == publish_message("t1") == f"office {public_ref('t1')}"


async def test_completed_run_opens_a_pr_and_asks_the_release_owner_once(
        sqlite_db, env, opened, monkeypatch) -> None:  # noqa: F811
    await _owner_online(monkeypatch)
    ex, broker = await _completed(sqlite_db)
    real, failures = broker_runs.release_run, [RuntimeError("database")]

    async def flaky(*args) -> None:
        if failures:
            raise failures.pop()
        await real(*args)

    monkeypatch.setattr(broker_runs, "release_run", flaky)
    await ex.pump()
    assert ("main", "t1") in ex.runs and (await _task(sqlite_db)).lease_holder == PRINCIPAL
    await ex.pump()
    task = await _task(sqlite_db)
    assert (task.status, task.lease_holder, ex.runs) == ("blocked", None, {})
    assert task.note.startswith(
        f"PR {PR_URL}, ветка {BRANCH}, SHA {SHA}. Запрос на выпуск отправлен: {OWNER}")
    assert opened == [(BRANCH, "main", "t1")]
    assert len(broker.submitted) == 1 and broker.cancelled == []
    (msg,) = await _requests(sqlite_db)
    assert (msg.from_agent, msg.to_agent, msg.task_id, msg.status) == (
        PRINCIPAL, OWNER, "t1", "request")
    assert all(text in msg.body for text in (PR_URL, "t1", SHA))


async def test_release_request_is_idempotent(sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    from office_e4_synthetic import open_task

    await _owner_online(monkeypatch)
    await open_task(sqlite_db, "t1")
    args = {"sender": PRINCIPAL, "room": "main", "task_id": "t1", "run_id": 101, "fencing": 1,
            "pr_url": PR_URL, "sha": SHA}
    first = await broker_release.request_release(**args)
    assert await broker_release.request_release(**args) == first
    assert first == f"Запрос на выпуск отправлен: {OWNER}"
    assert len(await _requests(sqlite_db)) == 1


@pytest.mark.parametrize(("owner", "line"), [
    ("", "OFFICE_BROKER_RELEASE_OWNER не задан"), ("broker-codex", "не задан"),
    (OWNER, f"{OWNER} сейчас не на связи"),
])
async def test_missing_release_owner_is_visible_on_the_card(
        sqlite_db, env, opened, monkeypatch, owner, line) -> None:  # noqa: F811
    monkeypatch.setenv(broker_release.OWNER_ENV, owner)
    ex, _ = await _completed(sqlite_db)
    await ex.pump()
    task = await _task(sqlite_db)
    assert task.status == "blocked" and PR_URL in task.note
    assert "Выпуск никому не передан" in task.note and line in task.note
    assert await _requests(sqlite_db) == []


async def test_error_while_opening_the_pr_keeps_the_run_completed(
        sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    async def broken(*_):
        raise RuntimeError("private detail")

    monkeypatch.setattr(broker_runs, "open_pull_request", broken)
    ex, broker = await _completed(sqlite_db)
    await ex.pump()
    task = await _task(sqlite_db)
    assert (task.status, ex.runs, len(broker.submitted)) == ("blocked", {}, 1)
    assert f"PR не открыт (internal_error), ветка {BRANCH}, SHA {SHA}" in task.note
    assert "private detail" not in task.note


async def test_shutdown_while_opening_the_pr_does_not_reopen_the_card(
        sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    async def interrupted(*_):
        raise asyncio.CancelledError

    monkeypatch.setattr(broker_runs, "open_pull_request", interrupted)
    ex, broker = await _completed(sqlite_db)
    with pytest.raises(asyncio.CancelledError):
        await ex.pump()
    await ex.stop()
    task = await _task(sqlite_db)
    assert (task.status, task.lease_holder, broker.cancelled) == ("blocked", None, [])
    assert "PR не открыт (executor_stopped)" in task.note and SHA in task.note


async def test_card_awaiting_the_owner_is_released_to_blocked(sqlite_db, env) -> None:  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    async with sqlite_db() as s:
        (await s.get(RoomTaskRow, ("main", "t1"))).waiting_decision_owner = "owner"
        await s.commit()
    broker.emit(101, "run.failed", error_class="X", message="m")
    await ex.pump()
    task = await _task(sqlite_db)
    assert (task.status, task.lease_holder, ex.runs) == ("blocked", None, {})


async def _attest(db) -> None:
    from vera_shared.room.task_events import record_event

    async with db() as s:
        await record_event(s, room="main", task_id="t1", kind="delegated_attestation", agent="dot")
        await s.commit()


async def test_attested_card_is_never_offered(sqlite_db, env) -> None:  # noqa: F811
    from office_e4_synthetic import open_task, router
    from vera_shared.office.dispatch import live

    await _ready(sqlite_db, FakeBroker())
    await open_task(sqlite_db, "t1")
    await _attest(sqlite_db)
    assert await live.offer_due(router(), "main", "t1") == 0


@pytest.mark.parametrize("finished", [True, False])
async def test_run_on_an_attested_card_ends_visibly_without_retry(
        sqlite_db, env, finished) -> None:  # noqa: F811
    from office_e4_synthetic import router
    from vera_shared.office.dispatch import live

    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    await _attest(sqlite_db)  # в проде событие ставится только на свободную карточку
    broker.emit(101, "run.started")
    if finished:
        broker.emit(101, "run.completed", final_text="done")
    await ex.pump()
    task = await _task(sqlite_db)
    assert (task.status, task.lease_holder, ex.runs) == ("open", None, {})
    assert ("completed" if finished else "only dot may finish it") in task.note
    assert broker.cancelled == ([] if finished else [101])
    assert await live.offer_due(router(), "main", "t1") == 0
    assert len(broker.submitted) == 1


@pytest.mark.parametrize(("published", "line"), [
    ({"branch": None, "head_sha": None, "error_class": "publish_failed"},
     "ПРАВКИ НЕ ОТПРАВЛЕНЫ в GitHub (publish_failed)"),
    ({"branch": None, "head_sha": None, "error_class": "workspace_path_refused"},
     "ПРАВКИ НЕ ОТПРАВЛЕНЫ в GitHub (workspace_path_refused): ветки и PR нет. "
     "Брокер отказал: правки затронули .github/"),
    ({"branch": None, "head_sha": None}, "изменений в репозитории нет"),
])
async def test_card_says_plainly_when_no_branch_was_pushed(
        sqlite_db, env, opened, monkeypatch, published, line) -> None:  # noqa: F811
    receipts: list[bool] = []

    async def receipt(*_, success, **__) -> None:
        receipts.append(success)

    monkeypatch.setattr(broker_runs, "save_receipt", receipt)
    ex, broker = await _completed(sqlite_db, **published)
    await ex.pump()
    task = await _task(sqlite_db)
    assert task.status == "blocked" and task.note.startswith(line) and opened == []
    assert receipts == ["error_class" not in published]
    assert ("изменений в репозитории нет" in task.note) == ("error_class" not in published)
    assert ex.runs == {} and len(broker.submitted) == 1


@pytest.fixture
def github(monkeypatch, tmp_path):
    token = tmp_path / "tok"
    token.write_text("secret-token\n")
    monkeypatch.setenv(broker_pr.TOKEN_FILE_ENV, str(token))
    monkeypatch.setenv(broker_pr.REPOS_ENV, "vera3=zapleo/muai, bad, x=y")
    return token


async def _open(handler, project_key: str = "vera3") -> PullRequest:
    return await broker_pr.open_pull_request({**PUBLISHED, "project_key": project_key}, "master",
                                             "private-name",
                                             transport=httpx.MockTransport(handler))


async def test_pull_request_needs_a_mapped_repo_and_a_token(monkeypatch, github) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"html_url": "https://github.com/zapleo/muai/pull/9"})

    assert broker_pr.github_repos() == {"vera3": "zapleo/muai"}
    assert (await _open(handler)).url == "https://github.com/zapleo/muai/pull/9"
    (request,) = seen
    assert request.url.path == "/repos/zapleo/muai/pulls"
    assert request.headers["Authorization"] == "Bearer secret-token"
    assert b"private-name" not in request.content
    assert (await _open(handler, "other")).reason == "repo_unmapped"
    github.write_bytes(b"\xff\xfe")
    assert (await _open(handler)).reason == "token_missing"
    monkeypatch.delenv(broker_pr.TOKEN_FILE_ENV)
    assert (await _open(handler)).reason == "token_missing"
    assert len(seen) == 1


@pytest.mark.parametrize("first", ["timeout", 422, 502, "bad_json"])
async def test_existing_pull_request_is_found_by_its_branch(github, first) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            assert dict(request.url.params) == {"state": "open",
                                                "head": "zapleo:office/vera3/run-5"}
            return httpx.Response(200, json=[
                {"html_url": "https://github.com/zapleo/muai/pull/1", "head": {"ref": "other"}},
                {"html_url": "https://github.com/zapleo/muai/pull/9",
                 "head": {"ref": PUBLISHED["branch"]}}])
        if first == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(201, text="<html>") if first == "bad_json" else httpx.Response(first)

    assert await _open(handler) == PullRequest("https://github.com/zapleo/muai/pull/9")


@pytest.mark.parametrize(("status", "lookup", "reason", "calls"), [
    (422, "[]", "github_http_422", 2), (422, "<html>", "github_http_422", 2),
    (403, "[]", "github_http_403", 1),
])
async def test_reason_of_the_refusal_survives_the_lookup(github, status, lookup, reason,
                                                         calls) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.method)
        return httpx.Response(200, text=lookup) if request.method == "GET" else httpx.Response(status)

    assert await _open(handler) == PullRequest(None, reason)
    assert len(seen) == calls
