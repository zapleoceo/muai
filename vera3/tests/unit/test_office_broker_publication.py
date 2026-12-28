"""What leaves Office with a finished broker run: neutral public text, the PR and its lookup,
the release request, and a completed outcome that survives failures up to the release."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_access_kit import REPO, prove_access  # noqa: E402
from test_office_broker_executor import (  # noqa: E402, F401
    PRINCIPAL,
    FakeBroker,
    _offered,
    _ready,
    _row,
    env,
)
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow  # noqa: E402
from vera_shared.office.executors import (  # noqa: E402
    broker_branch,
    broker_pr,
    broker_release,
    broker_runs,
)
from vera_shared.office.executors.broker_instructions import (  # noqa: E402
    PROPOSED,
    UNCHECKED,
    apply_first,
    read_first,
    review_notice,
)
from vera_shared.office.executors.broker_pr import PullRequest  # noqa: E402
from vera_shared.office.executors.broker_public import (  # noqa: E402
    public_ref,
    publish_message,
    pull_request_body,
)
from vera_shared.office.registry.access_workspaces_service import (  # noqa: E402
    WorkspaceGrant,
    register_workspace,
)
from vera_shared.office.routing.grants_service import set_project_grants  # noqa: E402
from vera_shared.room.qa_source import unapplied, unapplied_in_diff  # noqa: E402

pytestmark = pytest.mark.asyncio
SHA = "b" * 40
BRANCH = "office/office/run-101"
PR_URL = "https://github.com/o/r/pull/7"
OWNER = "claude-duet"
PUBLISHED = {"project_key": "vera3", "branch": "office/vera3/run-5"}


@pytest.fixture
def opened(monkeypatch) -> list[tuple]:
    seen: list[tuple] = []

    async def fake_open(published, base, task_id, replaces):
        seen.append((published["branch"], base, task_id))
        return PullRequest(PR_URL)

    monkeypatch.setattr(broker_runs, "open_pull_request", fake_open)
    return seen


async def _grant(*principals: str) -> None:
    await set_project_grants(room="main", project="Office", principals=list(principals),
                             changed_by="owner", reason="тест")


async def _running(db) -> tuple:
    """Прогон 101 идёт; запись владельца о рабочей папке и допуск получателя выпуска есть."""
    broker = FakeBroker()
    ex = await _ready(db, broker)
    await _grant(PRINCIPAL, OWNER)
    await register_workspace(WorkspaceGrant(
        workspace_id="aibroker-claude-office", room="main", project="Office", repo=REPO,
        principal=PRINCIPAL, machine="server", path="/var/lib/aibroker/office"),
        by="owner", reason="тест")
    await prove_access(db)
    await _offered(db, ex)
    return ex, broker


async def _completed(db, **published) -> tuple:
    ex, broker = await _running(db)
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

    async def flaky(*args, **kw) -> None:
        if failures:
            raise failures.pop()
        await real(*args, **kw)

    monkeypatch.setattr(broker_runs, "release_run", flaky)
    await ex.pump()
    assert ("main", "t1") in ex.runs and (await _task(sqlite_db)).lease_holder == PRINCIPAL
    await ex.pump()
    task = await _task(sqlite_db)
    assert (task.status, task.lease_holder, ex.runs) == ("blocked", None, {})
    assert task.note.startswith(f"PR {PR_URL}, ветка {BRANCH}, SHA {SHA}. "
                                f"Запрос на выпуск получит {OWNER} после освобождения")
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
    args = {"owner": OWNER, "sender": PRINCIPAL, "room": "main", "task_id": "t1", "run_id": 101,
            "pr_url": PR_URL, "sha": SHA}
    assert await broker_release.request_release(**args)
    assert await broker_release.request_release(**args)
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
    await ex.stop(cancel=True)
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
     "Брокер отказал: правки затронули настройки инструментов (.claude/"),
    ({"branch": None, "head_sha": None, "error_class": "publish_failed",
      "message": "refused path:\n .claude/settings.json " + "x" * 400},
     "ПРАВКИ НЕ ОТПРАВЛЕНЫ в GitHub (publish_failed): ветки и PR нет. "
     "Ответ брокера: refused path: .claude/settings.json xxx"),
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
    assert "x" * 300 not in task.note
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

    assert await _open(handler) == PullRequest("https://github.com/zapleo/muai/pull/9",
                                               notice=UNCHECKED)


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

    assert await _open(handler) == PullRequest(None, reason, UNCHECKED)
    assert len(seen) == calls


@pytest.mark.parametrize(("answer", "notice"), [
    ((200, {"files": [{"filename": "src/a.py"}]}), None),
    ((200, {"files": [{"filename": "VERA.md"}, {"filename": "vera3/tests/conftest.py"}]}),
     read_first(["VERA.md", "conftest.py"])),
    ((200, {"files": [{"filename": "docs/old.md",
                       "previous_filename": "vera3/docs/conventions.md"}]}),
     read_first(["conventions.md"])),
    ((200, {"files": [{"filename": f"src/{n}.py"} for n in range(300)]}), UNCHECKED),
    ((200, {"files": []}), UNCHECKED), ((200, []), UNCHECKED), ((404, {}), UNCHECKED),
    ("timeout", UNCHECKED),
])
async def test_changed_instructions_are_named_in_the_pull_request(github, answer, notice) -> None:
    import json

    bodies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            bodies.append(json.loads(request.content)["body"])
            return httpx.Response(201, json={"html_url": PR_URL})
        assert request.url.path == f"/repos/zapleo/muai/compare/{'a' * 40}...{SHA}"
        if answer == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(answer[0], json=answer[1])

    pr = await broker_pr.open_pull_request(
        {**PUBLISHED, "base_sha": "a" * 40, "head_sha": SHA}, "master", "t1",
        transport=httpx.MockTransport(handler))
    assert pr == PullRequest(PR_URL, notice=notice)
    (body,) = bodies
    assert body == pull_request_body("t1", notice)
    assert ("инструкции для агентов" in body) is (notice is not None)
    assert f"карточка `{public_ref('t1')}`" in body and "нужна проверка перед слиянием." in body
    assert OWNER not in body and "DOT" not in body


async def test_card_and_release_request_name_the_changed_instructions(
        sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    notice = read_first(["VERA.md"])

    async def with_notice(*_) -> PullRequest:
        return PullRequest(PR_URL, notice=notice)

    await _owner_online(monkeypatch)
    monkeypatch.setattr(broker_runs, "open_pull_request", with_notice)
    ex, _ = await _completed(sqlite_db)
    await ex.pump()
    assert (await _task(sqlite_db)).note.startswith(
        f"PR {PR_URL}, ветка {BRANCH}, SHA {SHA}. {notice}. ")
    (msg,) = await _requests(sqlite_db)
    assert notice in msg.body

UNCONFIRMED = "workspace_publish_unconfirmed"


def _lookup(monkeypatch, state: str) -> list[str]:
    seen: list[str] = []

    async def fake(published):
        seen.append(published["branch"])
        return state

    monkeypatch.setattr(broker_runs, "look_up_branch", fake)
    return seen


@pytest.mark.parametrize(("state", "line"), [
    ("unknown", "ветка может там быть"), ("other_commit", "с другим коммитом"),
    ("absent", "такой ветки нет"),
])
async def test_unconfirmed_branch_is_looked_up_and_the_result_is_stated(
        sqlite_db, env, opened, monkeypatch, state, line) -> None:  # noqa: F811
    seen = _lookup(monkeypatch, state)
    ex, broker = await _completed(sqlite_db, error_class=UNCONFIRMED)
    await ex.pump()
    task = await _task(sqlite_db)
    assert (task.status, seen, opened, len(broker.submitted)) == ("blocked", [BRANCH], [], 1)
    assert task.note.startswith(f"ОТПРАВКА ПРАВОК НЕ ПОДТВЕРЖДЕНА: ветка {BRANCH}, SHA {SHA}")
    assert line in task.note and "ветки и PR нет" not in task.note


async def test_branch_found_on_github_gets_its_pull_request(
        sqlite_db, env, opened, monkeypatch) -> None:  # noqa: F811
    _lookup(monkeypatch, "confirmed")
    ex, _ = await _completed(sqlite_db, error_class=UNCONFIRMED)
    await ex.pump()
    task = await _task(sqlite_db)
    assert opened == [(BRANCH, "main", "t1")]
    assert task.status == "blocked" and task.note.startswith(f"PR {PR_URL}, ветка {BRANCH}")


async def _ended(db, kind: str, *events: str) -> tuple:
    ex, broker = await _running(db)
    for type_ in events:
        broker.emit(101, type_, project_key="office", branch=BRANCH, head_sha=SHA, files=1)
    if kind:
        broker.emit(101, f"run.{kind}", error_class="worker_lost", message="m")
    return ex, broker


async def _not_rerun(db, broker: FakeBroker) -> None:
    from datetime import timedelta

    from office_e4_synthetic import router
    from vera_shared.office.dispatch import live, retry

    async with db() as s:
        (await s.get(RoomTaskRow, ("main", "t1"))).created_at -= timedelta(hours=30)
        await s.commit()
    assert await live.offer_due(router(), "main", "t1") == 0
    assert await retry.retry_pass(router()) == 0 and len(broker.submitted) == 1


@pytest.mark.parametrize("kind", ["failed", "cancelled"])
async def test_branch_of_a_lost_or_cancelled_run_goes_to_review_and_is_not_rerun(
        sqlite_db, env, opened, kind) -> None:  # noqa: F811
    ex, broker = await _ended(sqlite_db, kind, "workspace.publishing", "workspace.published")
    await ex.pump()
    task = await _task(sqlite_db)
    assert (task.status, task.lease_holder) == ("blocked", None)
    assert opened == [(BRANCH, "master", "t1")]
    assert task.note.startswith(f"PR {PR_URL}, ветка {BRANCH}, SHA {SHA}") and kind in task.note
    await _not_rerun(sqlite_db, broker)


async def test_worker_lost_right_after_the_push_is_unconfirmed(
        sqlite_db, env, opened, monkeypatch) -> None:  # noqa: F811
    seen = _lookup(monkeypatch, "unknown")
    ex, broker = await _ended(sqlite_db, "failed", "workspace.publishing")
    await ex.pump()
    task = await _task(sqlite_db)
    assert task.status == "blocked" and seen == [BRANCH] and opened == []
    assert "НЕ ПОДТВЕРЖДЕНА" in task.note and BRANCH in task.note and "worker_lost" in task.note
    await _not_rerun(sqlite_db, broker)


async def test_lost_run_whose_branch_is_absent_goes_on(
        sqlite_db, env, opened, monkeypatch) -> None:  # noqa: F811
    _lookup(monkeypatch, "absent")
    ex, broker = await _ended(sqlite_db, "failed", "workspace.publishing")
    await ex.pump()
    await ex.pump()
    assert (await _task(sqlite_db)).status == "in_progress" and len(broker.submitted) == 2


async def test_publishing_alone_does_not_end_the_run(sqlite_db, env) -> None:  # noqa: F811
    ex, _ = await _ended(sqlite_db, "", "workspace.publishing")
    await ex.pump()
    task = await _task(sqlite_db)
    assert list(ex.runs) == [("main", "t1")] and task.lease_holder == PRINCIPAL
    assert "отправляет ветку" in task.last_progress_text


@pytest.mark.parametrize(("answer", "state"), [
    ((200, [{"ref": "refs/heads/office/vera3/run-50", "object": {"sha": SHA}},
            {"ref": "refs/heads/office/vera3/run-5", "object": {"sha": SHA}}]), "confirmed"),
    ((200, [{"ref": "refs/heads/office/vera3/run-5", "object": {"sha": "c" * 40}}]),
     "other_commit"),
    ((200, [{"ref": "refs/heads/office/vera3/run-50", "object": {"sha": SHA}}]), "absent"),
    ((200, []), "absent"), ((200, {}), "unknown"), ((404, {}), "unknown"), ((403, {}), "unknown"),
    ("timeout", "unknown"),
])
async def test_exact_branch_lookup(github, answer, state) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == (
            "GET", "/repos/zapleo/muai/git/matching-refs/heads/office/vera3/run-5")
        if answer == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(answer[0], json=answer[1])

    assert await broker_branch.look_up_branch(
        {**PUBLISHED, "head_sha": SHA}, transport=httpx.MockTransport(handler)) == state


async def test_branch_lookup_needs_a_repo_a_token_and_a_plain_name(github, monkeypatch) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    transport = httpx.MockTransport(handler)
    for changes in ({"project_key": "other"}, {"branch": "a..b"}, {"branch": "a?b"}):
        assert await broker_branch.look_up_branch({**PUBLISHED, "head_sha": SHA, **changes},
                                                  transport=transport) == "unknown"
    monkeypatch.delenv(broker_pr.TOKEN_FILE_ENV)
    assert await broker_branch.look_up_branch({**PUBLISHED, "head_sha": SHA},
                                              transport=transport) == "unknown"


OLD = {"state": "open", "title": f"office {public_ref('t1')}", "body": None, "base": {"ref": "master", "sha": "c" * 40},
       "head": {"ref": "office/vera3/run-4", "sha": "a" * 40, "repo": {"full_name": "zapleo/muai"}}}


@pytest.mark.parametrize("state", ["open", "closed"])
async def test_rework_from_the_base_names_the_previous_pull_request_and_leaves_it(github, state) -> None:
    import json

    sent: list[tuple] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={**OLD, "state": state} if request.url.path.endswith("/pulls/8") else {})
        sent.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(201, json={"html_url": "https://github.com/zapleo/muai/pull/9"})

    pr = await broker_pr.open_pull_request({**PUBLISHED, "project_key": "vera3"}, "master", "t1",
                                           "https://github.com/zapleo/muai/pull/8",
                                           transport=httpx.MockTransport(handler))
    assert pr.url == "https://github.com/zapleo/muai/pull/9"
    ((method, path, body),) = sent
    assert (method, path, body["base"]) == ("POST", "/repos/zapleo/muai/pulls", "master")
    assert "доработка #8" in body["body"]


@pytest.mark.parametrize("state", ["open", "closed"])
async def test_a_continued_branch_keeps_its_open_pull_request(github, state) -> None:
    """Прогон отправил правки в ветку прошлого PR: новый PR нужен, только если прошлый уже закрыт."""
    import json

    sent: list[dict] = []
    compared: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "/compare/" in request.url.path:
            compared.append(request.url.path.rpartition("/")[2])
            return httpx.Response(200, json={"files": [{"filename": "VERA.md"}]})
        if request.method == "GET":
            return httpx.Response(200, json={**OLD, "state": state})
        sent.append(json.loads(request.content))
        return httpx.Response(201, json={"html_url": "https://github.com/zapleo/muai/pull/9"})

    old = "https://github.com/zapleo/muai/pull/8"
    pr = await broker_pr.open_pull_request(
        {**PUBLISHED, "branch": "office/vera3/run-4", "base_sha": "a" * 40, "head_sha": SHA},
        "office/vera3/run-4", "t1", old, transport=httpx.MockTransport(handler))
    assert compared == [f"{'c' * 40}...{SHA}"] and pr.notice == read_first(["VERA.md"])
    if state == "open":
        assert pr.url == old and sent == []
    else:
        assert pr.url.endswith("/9") and len(sent) == 1
        assert (sent[0]["head"], sent[0]["base"]) == ("office/vera3/run-4", "master")


@pytest.mark.parametrize(("pull", "continued"), [
    (OLD, True), ({**OLD, "state": "closed"}, False), ({}, False),
    ({**OLD, "head": {**OLD["head"], "ref": "claude/fix"}}, False),
    ({**OLD, "head": {**OLD["head"], "ref": "office/other/run-4"}}, False),
    ({**OLD, "title": f"office {public_ref('t2')}"}, False),
    ({**OLD, "head": {**OLD["head"], "ref": "master"}}, False),
    ({**OLD, "head": {**OLD["head"], "repo": {"full_name": "someone/muai"}}}, False),
])
async def test_only_an_open_pull_request_of_an_executor_is_continued(github, monkeypatch, pull, continued) -> None:
    from functools import partial

    from vera_shared.office.executors import broker_continue
    from vera_shared.office.executors.broker_return_kinds import FROM_BASE, Rework

    asked = httpx.MockTransport(lambda _: httpx.Response(200, json=pull))
    monkeypatch.setattr(broker_continue, "previous_pull", partial(broker_pr.previous_pull, transport=asked))
    first = Rework(f"Доработка. {FROM_BASE}", ("нет теста",), "https://github.com/zapleo/muai/pull/8")
    rework = await broker_continue.continue_previous("vera3", "t1", first)
    if continued:
        assert (rework.branch, rework.sha) == ("office/vera3/run-4", "a" * 40)
        assert broker_continue.CONTINUED in rework.brief and FROM_BASE not in rework.brief
    else:
        assert rework == first


async def test_a_patch_of_protected_files_is_named_for_the_reviewer() -> None:
    patch = "office-proposed/run-7.patch"

    async def notice(files: list[dict]) -> str | None:
        transport = httpx.MockTransport(lambda _r: httpx.Response(200, json={"files": files}))
        async with httpx.AsyncClient(transport=transport) as client:
            return await review_notice(client, "https://api.github.com/repos/o/r",
                                       {"base_sha": "c" * 40, "head_sha": "d" * 40})

    said = await notice([{"filename": patch, "status": "added"}])
    assert said == apply_first([patch]) and said.startswith(PROPOSED)
    assert await notice([{"filename": patch, "status": "added"}, {"filename": "VERA.md"}]) == (
        f"{read_first(['VERA.md'])}. {apply_first([patch])}")
    assert await notice([{"filename": patch, "status": "removed"}]) is None
    assert await notice([{"filename": "office-proposed/notes.patch"}]) is None


def test_an_unapplied_patch_is_not_accepted() -> None:
    patch = "office-proposed/run-7.patch"
    added = f"diff --git a/{patch} b/{patch}\nnew file mode 100644\n+diff --git a/x b/x\n"
    assert patch in unapplied_in_diff(added)
    assert unapplied_in_diff(f"diff --git a/{patch} b/{patch}\ndeleted file mode 100644\n") is None
    assert unapplied_in_diff(f"+diff --git a/{patch} b/{patch}\n") is None
    assert unapplied(["vera3/x.py"]) is None and patch in unapplied([patch])
