"""Выпуск без человека по зелёному CI: слияние, выкладка, закрытие карточки, отмена и возврат с причиной."""
from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from dashboard.console import pm_finished
from sqlalchemy import select, update
from test_office_broker_ci import (  # noqa: F401
    PRINCIPAL,
    _handed_in,
    env,
    github,
    pickup,
)
from test_office_broker_ci import _look as _ci_pass
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import (
    RoomMessageRow,
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.office.auto_release import (
    NAME,
    cards,
    flow,
    hand_in,
    loop,
    steps,
    undo,
    words,
)
from vera_shared.office.auto_release.config import RULES, rule_for
from vera_shared.office.auto_release.outside import OUTSIDE
from vera_shared.office.dispatch.retry_repo import history
from vera_shared.office.executors import broker_pr, broker_runs
from vera_shared.office.executors.broker_return_offers import without_brokers
from vera_shared.office.executors.broker_return_state import AUTHOR_FIRST
from vera_shared.office.executors.broker_returns import pickup_returns
from vera_shared.office.files_in_work import in_work
from vera_shared.room import qa_submit, questions, task_lifecycle, task_take
from vera_shared.room.free_cards import free_cards
from vera_shared.room.source_kind import AGENT, HUMAN
from vera_shared.room.task_errors import StaleLease, TaskBusy
from vera_shared.room.task_events import record_event
from vera_shared.room.task_refs import validate_refs
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio

SHA, MERGE, OLD = "a" * 40, "d" * 40, "f" * 40
UNDO, LATER = "b" * 40, "7" * 40


def _iso(shift: float = 0) -> str:
    return (datetime.now(UTC) + timedelta(seconds=shift)).isoformat()


def _pull(number: int, sha: str) -> dict:
    return {"number": number, "node_id": f"PR_{number}", "title": "Правка меню", "state": "open", "draft": False, "merged": False,
            "mergeable": True, "merge_commit_sha": MERGE, "merged_at": _iso(-60), "body": "",
            "head": {"sha": sha, "ref": "topic"}, "base": {"ref": "master"}}


class Hub:
    """Один PR, прогоны CI, выкладки и отмена. Полный прогон появляется после снятия черновика."""

    def __init__(self, repo: str = "muai") -> None:
        self.rule = RULES[repo]
        self.message = "Merge pull request #7 from zapleoceo/topic\n\nПравка меню"
        self.pr = _pull(7, SHA)
        self.pr["base"]["ref"] = self.rule.branch
        self.undo: dict | None = None
        self.merge_answer, self.retry_answer, self.revert_answer = 200, 201, "ok"
        self.since, self.files = [""], ["vera3/menu.py"]
        self.runs: list[dict] = []
        self.short: set[int] = set()
        self.outside: set[int] = set()
        self.before = OLD
        self.calls: list[str] = []
        self.next_run: str | None = "success"

    def run(self, conclusion: str | None, *, event: str = "pull_request", sha: str = SHA, full: bool = True) -> dict:
        number = len(self.runs) + 1
        kind = self.rule.ci if event == "pull_request" else self.rule.deploy
        run = {"id": number, "run_number": number, "run_attempt": 1, "event": event, "head_sha": sha,
               "status": "completed" if conclusion else "in_progress", "conclusion": conclusion,
               "path": f".github/workflows/{kind}.yml", "created_at": _iso(), "run_started_at": _iso(number),
               "updated_at": _iso(), "html_url": f"https://ci/{number}", "display_title": "Правка меню"}
        self.runs.append(run)
        if not full:
            self.short.add(number)
        return run

    def deploy(self, conclusion: str | None, sha: str = MERGE) -> dict:
        return self.run(conclusion, event="push", sha=sha)

    def after(self, conclusion: str | None, sha: str = MERGE) -> dict:
        """Полный прогон основной ветки после слияния."""
        run = self.run(conclusion, event="workflow_dispatch", sha=sha)
        run["display_title"] = self.rule.after
        return run

    def _graphql(self, query: str, asked: dict) -> dict:
        if "revertPullRequest" in query:
            self.calls.append("revert")
            if self.revert_answer == "conflict":
                return {"errors": [{"message": "cannot be reverted"}]}
            self.undo = _pull(8, UNDO)
            return {"errors": [{"message": "timeout"}]} if self.revert_answer == "lost" else {
                "data": {"revertPullRequest": {"revertPullRequest": {"number": 8}}}}
        pull = self.pr if asked["id"] == "PR_7" else self.undo
        pull["draft"] = "convertPullRequestToDraft" in query
        self.calls.append("draft" if pull["draft"] else "ready")
        if not pull["draft"] and self.next_run != "nothing":
            self.run(self.next_run, sha=pull["head"]["sha"])
        return {"data": {}}

    def _merge(self, pull: dict, sent: dict) -> httpx.Response:
        assert sent.items() >= {"sha": pull["head"]["sha"], "merge_method": "merge"}.items()
        self.calls.append("merge" if pull is self.pr else "merge undo")
        if self.merge_answer != 200:
            return httpx.Response(self.merge_answer, json={
                "message": "Resource not accessible by token" if self.merge_answer == 403 else "Not mergeable"})
        self.message = f"Merge pull request #{pull['number']} from zapleoceo/topic\n\n{sent['commit_message']}"
        pull.update(merged=True, state="closed")
        return httpx.Response(200, json={"sha": MERGE, "merged": True})

    def _jobs(self, number: int) -> list[dict]:
        run = self.runs[number - 1]
        if run["event"] != "pull_request":
            steps = [{"name": f"{OUTSIDE}: мало места", "conclusion": "success"}] if number in self.outside else []
            return [{"id": 1, "name": "Deploy production", "conclusion": run["conclusion"], "steps": steps}]
        full = "skipped" if number in self.short else run["conclusion"]
        if self.rule.full is None:
            return [{"id": 1, "name": "docs", "conclusion": run["conclusion"]}]
        return [{"id": 1, "name": "docs", "conclusion": run["conclusion"]},
                {"id": 2, "name": f"{self.rule.full} (1)", "conclusion": full}]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        sent = json.loads(request.content) if request.content else {}
        if path == "/graphql":
            return httpx.Response(200, json=self._graphql(sent["query"], sent["variables"]))
        path = path.removeprefix(f"/repos/zapleoceo/{self.rule.repo}/")
        for pull in filter(None, (self.pr, self.undo)):
            if path == f"pulls/{pull['number']}/merge":
                return self._merge(pull, sent)
            if path == f"pulls/{pull['number']}" and method == "GET":
                return httpx.Response(200, json=pull)
        if path == "pulls":
            assert request.url.params["head"] == "zapleoceo:revert-7-topic"
            return httpx.Response(200, json=[self.undo] if self.undo else [])
        if path == f"commits/{MERGE}":
            return httpx.Response(200, json={"parents": [{"sha": self.before}, {"sha": SHA}],
                                             "commit": {"message": self.message}})
        if path == "pulls/7/files":
            return httpx.Response(200, json=[{"filename": name} for name in self.files])
        if path == "pulls/8/files":
            return httpx.Response(200, json=[{"filename": "vera3/menu.py"}])
        if path == "actions/runs":
            asked = request.url.params
            rows = [r for r in self.runs if (r["event"] == "pull_request" and r["head_sha"] == asked["head_sha"]
                                             if "head_sha" in asked else r["event"] != "pull_request")]
            return httpx.Response(200, json={"workflow_runs": rows})
        if path == f"compare/{OLD}...{MERGE}":
            return httpx.Response(200, json={"status": "ahead", "commits": [{"commit": {"message": said}} for said in (
                "Merge pull request #1305 from zapleoceo/codex/ci-mail-branch-only\n\nОфис · Не создавать отдельные инциденты", "правка внутри PR",
                "Merge pull request #1307 from zapleoceo/claude/reverent-elgamal-ae04d0\n\nfeat: связки карточек на доске")]})
        if path.startswith("compare/"):
            assert path.startswith(f"compare/{MERGE}...")
            status = "behind" if path.endswith(OLD) else "ahead"
            return httpx.Response(200, json={"status": status, "commits": [
                {"commit": {"message": said}} for said in self.since]})
        if path.endswith("/logs"):
            return httpx.Response(200, text="FAILED tests/unit/test_menu.py::test_opens")
        number = int(path.split("/")[2])
        if path.endswith("/rerun-failed-jobs"):
            self.calls.append("retry")
            if self.retry_answer == 201:
                self.runs[number - 1].update(status="queued", conclusion=None, run_attempt=2,
                                             run_started_at=_iso(100))
            return httpx.Response(self.retry_answer, json={"message": "Resource not accessible by token"})
        assert path.endswith("/jobs"), path
        return httpx.Response(200, json={"jobs": self._jobs(number)})

    async def tick(self) -> None:
        await loop.tick(httpx.MockTransport(self))


@pytest.fixture
def hub(sqlite_db, monkeypatch, tmp_path) -> Hub:
    token = tmp_path / "release-token"
    token.write_text("t0ken", encoding="utf-8")
    monkeypatch.setenv(broker_pr.TOKEN_FILE_ENV, str(token))
    monkeypatch.setitem(RULES, "muai", replace(RULES["muai"], full="test-shard", after=None))
    return Hub()


async def _record(db, kind: str, task_id: str = "t1", *, agent: str = "claude", **extra) -> None:
    async with db() as s:
        await record_event(s, room="main", task_id=task_id, kind=kind, agent=agent, **extra)
        await s.commit()


async def _handed(db, task_id: str = "t1", *, repo: str = "muai", holder: str | None = "claude",
                  progress: str | None = None, refs: list[dict] | None = None, project: str = "muai") -> None:
    """Исполнитель указал PR в карточке и сдал её: state=review."""
    now = utc_naive_now()
    refs = validate_refs(refs or [{"kind": "url", "ref": f"https://github.com/zapleoceo/{repo}/pull/7"}])
    async with db() as s:
        s.add(RoomTaskRow(room="main", task_id=task_id, title="Правка меню", created_by="dima",
                          status="in_progress" if holder else "open", fencing_token=1, paths=[], project=project,
                          auto_pickup=True, lease_holder=holder, lease_until=now + timedelta(hours=1), created_at=now,
                          refs=refs))
        await s.commit()
    if progress:
        await _record(db, "progress", task_id, text=progress)
    await _record(db, "review", task_id, fencing_token=1)


async def _card(db, task_id: str = "t1") -> RoomTaskRow:
    async with db() as s:
        return await s.get(RoomTaskRow, ("main", task_id))


async def _events(db, kind: str) -> list[RoomTaskEventRow]:
    async with db() as s:
        return list(await s.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.kind == kind).order_by(RoomTaskEventRow.id)))


async def _messages(db) -> list[RoomMessageRow]:
    async with db() as s:
        return list(await s.scalars(select(RoomMessageRow).order_by(RoomMessageRow.id)))


async def _ticks(hub: Hub, count: int) -> None:
    for _ in range(count):
        await hub.tick()


async def _steps(db) -> list[str]:
    return [e.data["step"] for e in await _events(db, "metadata_updated") if e.data.get("action") == "auto_release"]


@pytest.mark.parametrize("repo", [name for name, rule in RULES.items() if rule.deploy])
async def test_handed_in_pr_is_merged_deployed_and_closed_without_qa(sqlite_db, hub, monkeypatch, repo) -> None:
    hub = Hub(repo)
    await _handed(sqlite_db, repo=repo, progress="Готово.\nИтог для владельца: Меню открывается с первого нажатия.")
    hub.run("success")
    if hub.rule.after:
        hub.after("success")
    await hub.tick()
    card = await _card(sqlite_db)
    assert card.lease_holder == NAME and card.fencing_token == 2 and hub.calls == []
    assert [m.to_agent for m in await _messages(sqlite_db)] == ["claude"]
    await _ticks(hub, 2)
    assert hub.calls == ["merge"] and (await _card(sqlite_db)).status == "in_progress"  # выкладки ещё нет
    hub.deploy("success")
    await _ticks(hub, 2)
    assert (await _card(sqlite_db)).status == "done" and hub.calls == ["merge"]
    (done,) = await _events(sqlite_db, "done")
    assert done.data["owner_result"] == "Меню открывается с первого нажатия."
    assert await _steps(sqlite_db) == ["merging", "merged", "deployed"]
    async with sqlite_db() as s:
        kinds = set(await s.scalars(select(RoomTaskEventRow.kind)))
    assert not [kind for kind in kinds if kind.startswith("qa_")]


@pytest.mark.parametrize("repo, said", [
    ("academy", "автоматической выкладки в проекте нет"),
    ("Webworms", "проверок и автоматической выкладки в проекте нет")])
async def test_project_without_a_deploy_is_merged_and_closed_at_once(sqlite_db, hub, monkeypatch, repo, said) -> None:
    hub = Hub(repo)
    await _handed(sqlite_db, repo=repo)
    if hub.rule.ci:
        await _ticks(hub, 1)
        run = hub.run(None)
        await _ticks(hub, 2)
        assert hub.calls == []  # проверка есть, её ждём
        run.update(status="completed", conclusion="success")
    await _ticks(hub, 3)
    card = await _card(sqlite_db)
    assert card.status == "done" and card.note == f"Слито {MERGE}, {said}" and hub.calls == ["merge"]


async def test_project_without_checks_never_merges_a_draft_or_a_conflict(sqlite_db, hub, monkeypatch) -> None:
    hub = Hub("Webworms")
    await _handed(sqlite_db, repo="Webworms")
    hub.pr["mergeable"] = False
    await _ticks(hub, 2)
    assert hub.calls == [] and "конфликт" in (await _card(sqlite_db)).note


async def test_docs_of_zapleo_wait_for_ci_but_not_for_a_deploy(sqlite_db, hub, monkeypatch) -> None:
    hub = Hub("zapleo.com")
    hub.files = ["README.md", "docs/plan.txt"]
    await _handed(sqlite_db, repo="zapleo.com")
    run = hub.run(None)
    await _ticks(hub, 2)
    assert hub.calls == []
    run.update(status="completed", conclusion="success")
    await _ticks(hub, 2)
    assert (await _card(sqlite_db)).status == "done" and hub.calls == ["merge"]


async def test_short_run_is_not_enough_and_the_full_one_is_started(sqlite_db, hub) -> None:
    await _handed(sqlite_db)
    hub.run("success", full=False)
    await _ticks(hub, 2)
    assert hub.calls == ["draft", "ready"]
    await hub.tick()
    assert hub.calls == ["draft", "ready", "merge"]


async def test_green_run_with_tests_counts_after_a_later_run_without_them(sqlite_db, hub) -> None:
    await _handed(sqlite_db)
    hub.run("success")
    hub.run("success", full=False)
    await _ticks(hub, 2)
    assert hub.calls == ["merge"]


@pytest.fixture
def quick(hub, monkeypatch) -> Hub:
    """Репозиторий, где PR выпускает короткая проверка, а полный прогон идёт после слияния."""
    hub.rule = replace(RULES["muai"], full=None, after="Full tests of master")
    monkeypatch.setitem(RULES, "muai", hub.rule)
    return hub


@pytest.mark.parametrize("full", ["absent", None, "success", "failure", "cancelled"])
async def test_green_deploy_closes_card_on_next_tick_regardless_of_full_run(sqlite_db, quick, monkeypatch, full) -> None:
    await _handed(sqlite_db)
    quick.run("success", full=False)
    await _ticks(quick, 2)
    assert quick.calls == ["merge"]
    deploy = quick.deploy(None)
    if full != "absent":
        quick.after(full)
    quick.after(None)["display_title"] = "Superseded background dispatch"
    await quick.tick()
    assert (await _card(sqlite_db)).lease_holder == NAME

    async def unexpected_check(*_args) -> None:
        pytest.fail("Закрытие карточки не должно читать полный прогон")

    monkeypatch.setattr(flow.GitHub, "checked", unexpected_check)
    deploy.update(status="completed", conclusion="success")
    await quick.tick()
    card = await _card(sqlite_db)
    assert card.status == "done" and quick.calls == ["merge"]
    assert deploy["html_url"] in card.note
    assert (await _steps(sqlite_db)).count("deployed") == 1
    await _ticks(quick, 2)
    assert (await _card(sqlite_db)).status == "done" and quick.calls == ["merge"]
    assert (await _steps(sqlite_db)).count("deployed") == 1


async def test_pr_that_starts_no_ci_is_merged_and_closed_at_once(sqlite_db, quick) -> None:
    quick.files = ["vera3/docs/office-dispatch.md", "README.md"]
    await _handed(sqlite_db)
    await _ticks(quick, 3)
    card = await _card(sqlite_db)
    assert quick.calls == ["merge"] and card.status == "done" and "выкладка не нужна" in card.note


async def test_paths_that_start_ci_match_the_workflow() -> None:
    text = (Path(__file__).parents[3] / ".github/workflows/deploy.yml").read_text(encoding="utf-8")
    blocks = re.findall(r"    paths:\n((?:      - '.*'\n)+)", text)
    assert [re.findall(r"'(.*)'", block) for block in blocks] == [
        ["vera3/**", "!vera3/docs/**/*.md", ".github/workflows/deploy.yml"]] * 2, "поправьте Rule.paths для muai"
    rule = RULES["muai"]
    assert rule.skips_deploy(["vera3/docs/a.md", "vera3/docs/b/c.md", "CLAUDE.md"])
    assert not any(rule.skips_deploy(["vera3/docs/a.md", name]) for name in (
        "vera3/docs/a.png", "vera3/shared/a.md", ".github/workflows/deploy.yml"))
    assert not RULES["sim"].skips_deploy(["README.md"])
    assert ("run-name: ${{ inputs.background && inputs.receipt_sha && inputs.receipt_sha != github.sha "
            f"&& 'Superseded background dispatch' || inputs.background && '{rule.after}' || '' }}}}") in text


async def test_fresh_red_check_beats_an_older_green_one(sqlite_db, quick) -> None:
    await _handed(sqlite_db)
    quick.run("success", full=False)
    quick.run("failure", full=False)
    await _ticks(quick, 2)
    card = await _card(sqlite_db)
    assert quick.calls == [] and card.status == "open" and "CI красный" in card.note


async def test_retry_does_not_move_the_blame_to_the_next_merge(sqlite_db, hub) -> None:
    run = await _merged(sqlite_db, hub)
    hub.deploy("failure", LATER)
    await hub.tick()
    run.update(status="completed", conclusion="failure")
    await hub.tick()
    assert hub.calls == ["merge", "retry", "revert"]


async def test_red_full_run_is_not_a_failed_deploy(sqlite_db, quick) -> None:
    await _handed(sqlite_db)
    quick.run("success", full=False)
    await _ticks(quick, 2)
    quick.after("failure")
    await _ticks(quick, 2)
    assert quick.calls == ["merge"] and (await _card(sqlite_db)).lease_holder == NAME  # выкладки ещё не было


async def test_failed_background_is_still_available_separately(quick) -> None:
    deploy = quick.deploy("success")
    failed = quick.after("failure")
    quick.after(None)["display_title"] = "Superseded background dispatch"
    async with httpx.AsyncClient(transport=httpx.MockTransport(quick)) as http:
        reader = flow.GitHub(http)
        receipt = await reader.deployed(quick.rule, MERGE)
        background = await reader.checked(quick.rule, MERGE)
    assert receipt.state == "green" and receipt.run["id"] == deploy["id"]
    assert background.state == "red" and background.run["id"] == failed["id"]


async def test_new_commit_needs_its_own_green_run(sqlite_db, hub) -> None:
    await _handed(sqlite_db)
    hub.run("success")
    await hub.tick()
    hub.pr["head"]["sha"] = OLD
    run = hub.run(None, sha=OLD)
    await _ticks(hub, 2)
    assert hub.calls == []
    run.update(status="completed", conclusion="success")
    await hub.tick()
    assert hub.calls == ["merge"]


async def test_two_green_prs_are_merged_in_one_tick(sqlite_db, hub, monkeypatch) -> None:
    await _handed(sqlite_db)
    await _handed(sqlite_db, "t2", refs=[{"kind": "url", "ref": "https://github.com/zapleoceo/muai/pull/8"}])
    hub.undo = _pull(8, UNDO)  # второй обычный PR
    hub.run("success")
    hub.run("success", sha=UNDO)
    await _ticks(hub, 2)
    assert sorted(hub.calls) == ["merge", "merge undo"]


@pytest.mark.parametrize("case", ["red", "conflict", "closed", "no_deploy", "refused", "cancelled", "retargeted",
                                  "reverted", "rolled_back", "drafted"])
async def test_every_refusal_returns_the_card_with_a_reason(sqlite_db, hub, monkeypatch, case) -> None:
    await _handed(sqlite_db)
    await hub.tick()
    said = {"red": "CI красный", "conflict": "конфликт", "closed": "закрыт без слияния",
            "no_deploy": "выкладка не началась", "refused": "отказался слить", "cancelled": "не дал итога",
            "retargeted": "направлен в dev", "reverted": "без этой правки", "rolled_back": "без этой правки",
            "drafted": "в черновик"}[case]
    if case in ("red", "cancelled"):
        hub.next_run = "failure" if case == "red" else "cancelled"
    elif case == "conflict":
        hub.pr["mergeable"] = False
    elif case == "closed":
        hub.pr["state"] = "closed"
    elif case == "refused":
        hub.merge_answer = 405
    elif case == "retargeted":
        hub.pr["base"]["ref"] = "dev"
    elif case == "drafted":
        hub.pr["draft"] = True
    elif case == "reverted":
        hub.since = ["ещё правка", f'Revert "меню"\n\nThis reverts commit {MERGE}, reversing changes']
        hub.deploy("success", LATER)
    elif case == "rolled_back":
        hub.deploy("success")
        hub.deploy("success", OLD)
    else:
        monkeypatch.setattr(flow, "STARTS", timedelta(0))
    ticks = max(flow.MAX_REFUSED, steps.MAX_RUNS) + 2 if case in {"refused", "cancelled"} else 8
    await _ticks(hub, ticks)
    card = await _card(sqlite_db)
    assert card.status == "open" and card.lease_holder is None
    assert card.note.startswith(words.RETURN) and said in card.note
    back = (await _messages(sqlite_db))[-1]
    assert back.to_agent == "claude" and back.status == "request" and said in back.body
    assert hub.calls.count("merge") == {
        "no_deploy": 1, "reverted": 1, "rolled_back": 1, "refused": flow.MAX_REFUSED}.get(case, 0)

    if case == "cancelled":
        assert len(hub.runs) == steps.MAX_RUNS


@pytest.mark.parametrize("holder", ["claude", None])
async def test_conflicted_pr_prefers_its_former_holder_for_rework(sqlite_db, hub, holder) -> None:
    await _handed(sqlite_db, holder=holder)
    await _record(sqlite_db, "offer_sent", data={"offer_epoch": 2, "retry": 1})
    await hub.tick()
    hub.pr["mergeable"] = False
    await hub.tick()
    async with sqlite_db() as s:
        task = await s.get(RoomTaskRow, ("main", "t1"))
        s.add_all([
            OfficeExecutorRow(executor_id=ident, principal=principal, runtime="mcp", machine="test")
            for ident, principal in (("server", PRINCIPAL), ("author", "claude"), ("peer", "dot"))
        ])
        await s.flush()
        past = await pickup_returns(s, "main", "t1")
        assert task.status == "open" and past.reworks == 1
        assert (await history(s, "main", "t1")).reopened_epoch == 2
        assert past.refusal(PRINCIPAL, utc_naive_now()) == AUTHOR_FIRST
        assert await without_brokers(s, task, ("server", "peer", "author")) == ("author",)
        assert await without_brokers(s, task, ("server", "peer")) == ("peer",)


async def _merged(db, hub) -> dict:
    """PR слит сервером, выкладка упала."""
    await _handed(db)
    hub.run("success")
    await _ticks(hub, 2)
    return hub.deploy("failure")


@pytest.mark.parametrize("migration", [False, True])
async def test_failed_deploy_is_retried_once_then_reverted(sqlite_db, hub, migration) -> None:
    hub.files = ["vera3/infra/migrations/155_x.sql"] if migration else ["vera3/menu.py"]
    run = await _merged(sqlite_db, hub)
    await _ticks(hub, 2)
    assert hub.calls == ["merge", "retry"]
    run.update(status="completed", conclusion="failure")
    await hub.tick()
    assert hub.calls[-1] == "revert"
    hub.run("success", sha=UNDO)
    await _ticks(hub, 3)
    assert hub.calls == ["merge", "retry", "revert", "merge undo"]
    card = await _card(sqlite_db)
    assert card.status == "open" and card.lease_holder is None and "отменено в PR #8" in card.note
    assert ("базу назад никто не откатывал" in card.note) is migration


async def test_deploy_stopped_by_the_server_is_repeated_and_never_reverted(sqlite_db, hub) -> None:
    run = await _merged(sqlite_db, hub)
    hub.outside.add(run["id"])
    await _ticks(hub, 3)
    assert hub.calls == ["merge"] and (await _steps(sqlite_db))[-1] == "waiting"
    for attempt in (2, 3):
        run.update(status="completed", conclusion="failure", run_attempt=attempt, updated_at=_iso(-16 * 60))
        await hub.tick()
    assert hub.calls == ["merge", "retry", "retry"]
    run.update(status="completed", conclusion="success")
    await hub.tick()
    assert (await _card(sqlite_db)).status == "done"


async def test_card_is_returned_with_the_reason_when_the_server_stays_full(sqlite_db, hub, monkeypatch) -> None:
    run = await _merged(sqlite_db, hub)
    hub.outside.add(run["id"])
    await hub.tick()
    monkeypatch.setattr(undo, "WAITS", timedelta(0))
    await hub.tick()
    card = await _card(sqlite_db)
    assert card.status == "open" and "мало места" in card.note and "отменять правку не нужно" in card.note
    assert hub.calls == ["merge"]


async def test_broken_change_is_reverted_even_after_the_server_was_full(sqlite_db, hub) -> None:
    """Место нашлось, и выкладка упала уже из-за самой правки: один повтор и отмена."""
    run = await _merged(sqlite_db, hub)
    hub.outside.add(run["id"])
    await hub.tick()
    hub.outside.clear()
    await hub.tick()
    assert hub.calls == ["merge", "retry"]
    hub.outside.add(run["id"])
    run.update(status="completed", conclusion="failure")
    await hub.tick()
    hub.outside.clear()
    run.update(run_attempt=3)
    await hub.tick()
    assert hub.calls[-1] == "revert"


async def test_neighbour_stopped_by_the_server_is_not_blamed(sqlite_db, hub) -> None:
    """Чужая выкладка раньше встала из-за места, эта упала сама: виновника вслепую не отменяют, но и чужую не ждут."""
    await _handed(sqlite_db)
    hub.run("success")
    await _ticks(hub, 2)
    hub.outside.add(hub.deploy("failure", sha=OLD)["id"])
    run = hub.deploy("failure")
    await hub.tick()
    assert hub.calls == ["merge", "retry"]
    run.update(status="completed", conclusion="failure")
    await hub.tick()
    card = await _card(sqlite_db)
    assert card.status == "open" and "Ничего не отменено" in card.note and "revert" not in hub.calls
    async with sqlite_db() as s:
        past = await pickup_returns(s, "main", "t1")
        assert past.kept_for(utc_naive_now()) is None


async def test_workflow_names_the_stops_the_change_did_not_cause() -> None:
    text = (Path(__file__).parents[3] / ".github/workflows/deploy.yml").read_text(encoding="utf-8")
    assert f'- name: "{OUTSIDE}: ${{{{ steps.failed.outputs.outside }}}}"' in text


async def test_successful_retry_closes_the_card(sqlite_db, hub) -> None:
    run = await _merged(sqlite_db, hub)
    await hub.tick()
    run.update(status="completed", conclusion="success")
    await hub.tick()
    assert (await _card(sqlite_db)).status == "done" and hub.calls == ["merge", "retry"]


@pytest.mark.parametrize("answer", ["conflict", "lost", "red"])
async def test_revert_is_opened_once_whatever_github_answers(sqlite_db, hub, answer) -> None:
    hub.revert_answer = answer
    run = await _merged(sqlite_db, hub)
    await hub.tick()
    run.update(status="completed", conclusion="failure")
    if answer == "red":
        hub.next_run = "failure"
    await _ticks(hub, 6)
    card = await _card(sqlite_db)
    assert hub.calls.count("revert") == 1 and hub.calls.count("merge undo") == (answer == "lost")
    assert card.status == "open" and {"conflict": "cannot be reverted", "lost": "отменено в PR #8",
                                      "red": "отмена PR #8: CI красный"}[answer] in card.note


async def test_revert_is_found_after_a_restart(sqlite_db, hub, monkeypatch) -> None:
    run = await _merged(sqlite_db, hub)
    await hub.tick()
    run.update(status="completed", conclusion="failure")

    async def crash(*_args) -> int:
        hub.undo = _pull(8, UNDO)
        raise httpx.ReadTimeout("no answer")

    with monkeypatch.context() as patched:
        patched.setattr("vera_shared.office.auto_release.github.GitHub.revert", crash)
        await hub.tick()
    hub.run("success", sha=UNDO)
    await _ticks(hub, 3)
    assert hub.calls == ["merge", "retry", "merge undo"] and "отменено в PR #8" in (await _card(sqlite_db)).note


async def test_neighbour_is_not_reverted_for_an_earlier_failure(sqlite_db, hub, monkeypatch) -> None:
    await _handed(sqlite_db)
    hub.run("success")
    await _ticks(hub, 2)
    hub.deploy("success", OLD)
    hub.deploy("failure", LATER)  # чужая правка сломала выкладку раньше
    hub.deploy("failure")
    await _ticks(hub, 3)
    assert hub.calls == ["merge"] and (await _card(sqlite_db)).lease_holder == NAME
    monkeypatch.setattr(undo, "OTHERS", timedelta(0))
    await hub.tick()
    assert "более ранней правки" in (await _card(sqlite_db)).note and hub.calls == ["merge"]


async def test_merge_made_by_a_person_is_never_reverted(sqlite_db, hub) -> None:
    await _handed(sqlite_db)
    await hub.tick()  # карточка у сервера, сам он не сливал
    hub.pr.update(merged=True, state="closed")
    hub.deploy("failure")
    await _ticks(hub, 2)
    assert not {"retry", "revert"} & set(hub.calls) and f"git revert -m 1 {MERGE}" in (await _card(sqlite_db)).note


@pytest.mark.parametrize("sent", [True, False])
async def test_merge_lost_in_a_restart_is_recorded_only_when_the_server_made_it(sqlite_db, hub, monkeypatch, sent) -> None:
    """Бота пересоздали после шага merging. Слияние вышло, или его тут же сделал человек на том же коммите."""
    await _handed(sqlite_db)
    hub.run("success")
    merge = hub._merge

    def killed(pull: dict, asked: dict) -> httpx.Response:
        if sent:
            merge(pull, asked)
        raise httpx.ReadError("bot restarted")

    monkeypatch.setattr(hub, "_merge", killed)
    await _ticks(hub, 2)
    assert "merging" in await _steps(sqlite_db) and "merged" not in await _steps(sqlite_db)
    hub.pr.update(merged=True, state="closed", merged_at=_iso(1))
    hub.deploy("failure")
    await _ticks(hub, 2)
    assert ("merged" in await _steps(sqlite_db)) is sent and ("retry" in hub.calls) is sent
    assert (f"git revert -m 1 {MERGE}" in ((await _card(sqlite_db)).note or "")) is not sent


async def test_human_merge_after_a_refused_server_one_is_never_reverted(sqlite_db, hub) -> None:
    await _handed(sqlite_db)
    hub.run("success")
    hub.merge_answer = 405
    await _ticks(hub, 2)
    assert hub.calls == ["merge"]
    hub.pr.update(merged=True, state="closed")
    hub.deploy("failure")
    await _ticks(hub, 2)
    assert hub.calls == ["merge"] and f"git revert -m 1 {MERGE}" in (await _card(sqlite_db)).note


@pytest.mark.parametrize("moment", ["retry", "revert", "merge undo"])
async def test_owner_pause_stops_the_undo_at_any_moment(sqlite_db, hub, moment) -> None:
    run = await _merged(sqlite_db, hub)
    done = ["merge"]
    if moment != "retry":
        await hub.tick()
        run.update(status="completed", conclusion="failure")
        done.append("retry")
    if moment == "merge undo":
        await hub.tick()
        hub.run("success", sha=UNDO)
        done.append("revert")
    await _record(sqlite_db, "paused", agent="owner", data={"by": "owner"}, source_kind="human")
    await _ticks(hub, 2)
    assert hub.calls == done and (await _card(sqlite_db)).lease_holder == NAME


async def test_missing_retry_right_is_told_and_nothing_is_reverted(sqlite_db, hub) -> None:
    hub.retry_answer = 403
    await _merged(sqlite_db, hub)
    await _ticks(hub, 2)
    assert hub.calls == ["merge", "retry"] and "GitHub не дал" in (await _card(sqlite_db)).note
    assert [m for m in await _messages(sqlite_db) if "Actions: Read and write" in m.body]


async def test_missing_right_keeps_the_card_and_is_told_once(sqlite_db, hub) -> None:
    await _handed(sqlite_db)
    hub.run("success")
    hub.merge_answer = 403
    await _ticks(hub, 4)
    assert (await _card(sqlite_db)).lease_holder == NAME
    assert len([m for m in await _messages(sqlite_db) if "Contents" in m.body]) == 1


async def test_owner_pause_stops_the_merge(sqlite_db, hub) -> None:
    await _handed(sqlite_db)
    hub.run("success")
    await hub.tick()
    await _record(sqlite_db, "paused", agent="owner", data={"by": "owner"}, source_kind="human")
    await _ticks(hub, 2)
    assert hub.calls == [] and (await _card(sqlite_db)).lease_holder == NAME


@pytest.mark.parametrize("case", ["merged_by_hand", "resumed", "older_ref", "personal"])
async def test_what_the_server_does_not_release(sqlite_db, hub, monkeypatch, case) -> None:
    url = "https://github.com/zapleoceo/{}/pull/7"
    refs = [{"kind": "url", "ref": url.format("muai")}, {"kind": "url", "ref": url.format("AIbroker")}]
    await _handed(sqlite_db, refs=refs if case == "older_ref" else None,
                  project="personal" if case == "personal" else "muai")
    hub.run("success")
    if case == "merged_by_hand":
        hub.pr.update(merged=True, state="closed")
    elif case == "resumed":
        await _record(sqlite_db, "resumed")
    await _ticks(hub, 3)
    card = await _card(sqlite_db)
    assert card.lease_holder == "claude" and card.fencing_token == 1 and hub.calls == []


@pytest.mark.parametrize("holder", ["claude", None])
async def test_handed_in_draft_is_returned_once_and_released_when_ready(sqlite_db, hub, holder) -> None:
    await _handed(sqlite_db, holder=holder)
    hub.pr["draft"] = True
    await _ticks(hub, 3)
    card = await _card(sqlite_db)
    assert card.status == "open" and card.lease_holder is None and hub.calls == []
    assert card.note.startswith(words.RETURN) and "Ready for review" in card.note
    (told,) = (m for m in await _messages(sqlite_db) if m.status == "request")
    assert told.to_agent == "claude" and "в черновик" in told.body
    assert not [m for m in await _messages(sqlite_db) if "Сам не сливай" in m.body]
    assert len(await _events(sqlite_db, "released")) == 1
    async with sqlite_db() as s:
        past = await pickup_returns(s, "main", "t1")
    assert past.reworks == 1

    hub.pr["draft"] = False
    await hub.tick()
    assert (await _card(sqlite_db)).status == "open"  # без новой сдачи сервер её не берёт
    await _record(sqlite_db, "review")
    hub.run("success")
    await _ticks(hub, 2)
    assert hub.calls == ["merge"] and (await _card(sqlite_db)).lease_holder == NAME


@pytest.mark.parametrize("case", ["another_holder", "closed"])
async def test_draft_return_leaves_other_cards_alone(sqlite_db, hub, case) -> None:
    await _handed(sqlite_db)
    hub.pr["draft"] = True
    if case == "closed":
        hub.pr["state"] = "closed"
    else:
        async with sqlite_db() as s:
            await s.execute(update(RoomTaskRow).values(lease_holder="codex", fencing_token=2))
            await s.commit()
        await _record(sqlite_db, "claimed", agent="codex", fencing_token=2)
    before = await _card(sqlite_db)
    await _ticks(hub, 2)
    card = await _card(sqlite_db)
    assert (card.status, card.lease_holder, card.fencing_token) == (
        before.status, before.lease_holder, before.fencing_token)
    assert await _messages(sqlite_db) == [] and hub.calls == []


@pytest.mark.parametrize("case", ["progress", "expired"])
async def test_hand_in_survives_a_progress_note_and_a_lost_lease(sqlite_db, hub, case) -> None:
    await _handed(sqlite_db, holder="claude" if case == "progress" else None)
    await _record(sqlite_db, "progress" if case == "progress" else "lease_expired", text="CI зелёный")
    hub.run("success")
    await _ticks(hub, 2)
    assert hub.calls == ["merge"] and (await _card(sqlite_db)).lease_holder == NAME


async def _submit(repo: str = "muai") -> dict:
    return await qa_submit.hand_in(room="main", task_id="t1", agent="claude", fencing_token=1, repo=repo, pr=7, sha=SHA)


async def _held(db, *, project: str = "muai", refs: tuple[str, ...] = ()) -> None:
    """Исполнитель держит карточку, state=review не ставил, ссылки на PR в ней нет."""
    now = utc_naive_now()
    async with db() as s:
        s.add(RoomTaskRow(room="main", task_id="t1", title="Правка меню", created_by="dima", status="in_progress",
                          fencing_token=1, paths=[], project=project, auto_pickup=False, lease_holder="claude",
                          lease_until=now + timedelta(hours=1), created_at=now,
                          refs=validate_refs([{"kind": "url", "ref": f"https://github.com/zapleoceo/{url}"} for url in refs])))
        await s.commit()
    await _record(db, "claimed", fencing_token=1)


async def _qa_events(db) -> list[str]:
    async with db() as s:
        return list(await s.scalars(select(RoomTaskEventRow.kind).where(RoomTaskEventRow.kind.like("qa_%"))))


@pytest.mark.parametrize("case", ["submit", "submit_then_review", "old_ref", "old_ref_then_review"])
async def test_handed_in_pr_is_released_without_a_review(sqlite_db, hub, case) -> None:
    """В карточке мог остаться прежний PR: выходит тот, что назван в сдаче. Проверки кода нет."""
    await _held(sqlite_db, refs=("muai/pull/5",) if case.startswith("old_ref") else ())
    assert (await _submit())["status"] == "qa_not_required"
    if case.endswith("then_review"):
        await _record(sqlite_db, "review")
    hub.run("success")
    await _ticks(hub, 2)
    assert hub.calls == ["merge"] and (await _card(sqlite_db)).lease_holder == NAME
    assert not await _qa_events(sqlite_db)


async def test_deployed_pr_is_not_queued_for_the_remainder_again(sqlite_db) -> None:
    await _held(sqlite_db, refs=("muai/pull/7",))
    await _record(sqlite_db, "metadata_updated", agent=NAME, fencing_token=1, source_kind="service",
                  data={"action": "auto_release", "step": "deployed", "repo": "muai", "pr": 7,
                        "merge": MERGE, "deploy": 52943899927, "rest": "Проверить готовность"})
    await _record(sqlite_db, "review", fencing_token=1)
    assert not await cards.releases()
    with pytest.raises(ValueError, match="уже выпущен"):
        await _submit()
    await qa_submit.hand_in(room="main", task_id="t1", agent="claude", fencing_token=1,
                            repo="muai", pr=8, sha=SHA)
    assert [release.pr for release in await cards.releases()] == [8]


async def test_a_pr_outside_the_release_is_linked_and_never_reviewed(sqlite_db) -> None:
    """Сданный PR виден в карточке и без автовыпуска: по ссылке его находят доска и письма CI. Повтор её не удваивает."""
    await _held(sqlite_db)
    answers = [await _submit(), await _submit()]
    assert {a["status"] for a in answers} == {"qa_not_required"}
    assert {"release" in a for a in answers} == {True}
    assert not await _qa_events(sqlite_db)
    assert [r["ref"].rpartition("/")[2] for r in (await _card(sqlite_db)).refs or ()] == ["7"]
    assert [e.data["sha"] for e in await _events(sqlite_db, "metadata_updated")] == [SHA, SHA]


async def test_only_an_unanswered_question_stops_the_hand_in(sqlite_db, quick) -> None:
    await _held(sqlite_db)
    async with sqlite_db() as s:
        s.add(asked := RoomTaskQuestionRow(room="main", task_id="t1", asked_by="pm", question="Где?", status="open"))
        await s.commit()
    with pytest.raises(TaskBusy, match="вопрос владельцу"):
        await _submit()
    await questions.answer(room="main", task_id="t1", qid=asked.qid, text="Слева", by="dot")
    await _submit()
    quick.run("success", full=False)
    await _ticks(quick, 2)
    quick.deploy("success")
    await _ticks(quick, 2)
    assert quick.calls == ["merge"] and (await _card(sqlite_db)).status == "done"


@pytest.mark.parametrize("taken_for_release", [False, True])
async def test_owner_answer_replacing_an_acked_answer_after_hand_in_stays_actionable(
    sqlite_db, quick, taken_for_release,
) -> None:
    await _held(sqlite_db)
    async with sqlite_db() as s:
        s.add(asked := RoomTaskQuestionRow(room="main", task_id="t1", asked_by="pm", question="Где?", status="open"))
        await s.commit()
    await questions.answer(room="main", task_id="t1", qid=asked.qid, text="Слева", by="dot")
    await questions.ack(room="main", task_id="t1", qid=asked.qid, agent="claude", fencing_token=1)
    await _submit()
    if taken_for_release:
        await quick.tick()
        assert (await _card(sqlite_db)).lease_holder == NAME

    await questions.answer(room="main", task_id="t1", qid=asked.qid, text="Справа")
    if not taken_for_release:
        with pytest.raises(TaskBusy, match="Владелец изменил ответ"):
            await _submit()
    quick.run("success", full=False)
    await _ticks(quick, 2)
    quick.deploy("success")
    quick.after("success")
    await _ticks(quick, 2)

    async with sqlite_db() as s:
        current = await s.get(RoomTaskQuestionRow, asked.qid)
        returned = await pickup_returns(s, "main", "t1")
    assert current.status == "answered" and current.ack_by is None
    assert returned.rework and returned.handed.pr.endswith("/pull/7")
    card = await _card(sqlite_db)
    assert (card.status, card.lease_holder) == (("open", None) if taken_for_release else ("in_progress", "claude"))
    assert quick.calls == []


async def test_server_executor_continues_the_pr_submitted_to_the_release(sqlite_db, hub) -> None:
    await _held(sqlite_db)
    await _submit()
    hub.run("failure")
    await _ticks(hub, 2)
    async with sqlite_db() as s:
        past = await pickup_returns(s, "main", "t1")
    assert (await _card(sqlite_db)).status == "open" and past.rework
    assert (past.handed.sha, past.handed.pr) == (SHA, "https://github.com/zapleoceo/muai/pull/7")


async def test_new_ref_after_a_submission_is_a_later_hand_in(sqlite_db, hub) -> None:
    await _held(sqlite_db)
    await qa_submit.hand_in(room="main", task_id="t1", agent="claude", fencing_token=1, repo="muai", pr=5, sha=SHA)
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).values(refs=validate_refs(
            [{"kind": "url", "ref": "https://github.com/zapleoceo/muai/pull/7"}])))
        await s.commit()
    await _record(sqlite_db, "review")
    hub.run("success")
    await _ticks(hub, 2)
    assert hub.calls == ["merge"]


@pytest.mark.parametrize(("project", "refs", "released"), [
    ("Veranda", (), True), ("sim", (), False), ("sim", ("veranda_my/pull/7",), True)])
async def test_submission_releases_only_the_project_of_the_card(sqlite_db, hub, monkeypatch, project, refs, released) -> None:
    """Чужой PR выходит, только если он указан в самой карточке."""
    hub = Hub("veranda_my")
    await _held(sqlite_db, project=project, refs=refs)
    assert (await _submit("veranda_my"))["status"] == "qa_not_required"
    hub.run("success")
    await _ticks(hub, 2)
    assert hub.calls == (["merge"] if released else [])


@pytest.mark.parametrize("case", ["paused", "resumed", "personal"])
async def test_submission_to_qa_is_stopped_like_any_hand_in(sqlite_db, hub, case) -> None:
    await _held(sqlite_db, project="personal" if case == "personal" else "muai")
    await _submit()
    hub.run("success")
    if case != "personal":
        await _record(sqlite_db, case)
    await _ticks(hub, 2)
    assert (await _card(sqlite_db)).lease_holder == "claude" and hub.calls == []


async def test_draft_with_an_open_owner_question_waits_for_the_answer(sqlite_db, hub) -> None:
    await _held(sqlite_db)
    await _submit()
    hub.pr["draft"] = True
    async with sqlite_db() as s:
        s.add(RoomTaskQuestionRow(room="main", task_id="t1", asked_by="pm", question="Где?", status="open"))
        await s.commit()
    await _ticks(hub, 2)
    card = await _card(sqlite_db)
    assert (card.lease_holder, card.fencing_token) == ("claude", 1) and await _messages(sqlite_db) == []


async def _ask(db, by: str = "pm") -> int:
    async with db() as s:
        s.add(asked := RoomTaskQuestionRow(room="main", task_id="t1", asked_by=by, question="Где?", status="open"))
        await s.commit()
    return asked.qid


async def _question_status(db, qid: int) -> str:
    async with db() as s:
        return (await s.get(RoomTaskQuestionRow, qid)).status


@pytest.mark.parametrize("asker", ["pm", "claude"])
@pytest.mark.parametrize("body", ["", "Не закрывать: вход в облако"])
async def test_deployed_release_lets_the_card_go_with_its_question_open(sqlite_db, quick, body, asker) -> None:
    quick.pr["body"] = body
    await _waits_for_deploy(sqlite_db, quick)
    qid = await _ask(sqlite_db, asker)
    await _ticks(quick, 2)
    card = await _card(sqlite_db)
    assert card.lease_holder == NAME and "deployed" not in await _steps(sqlite_db)

    quick.deploy("success")
    await _ticks(quick, 3)
    card = await _card(sqlite_db)
    assert (card.status, card.lease_holder, card.lease_until) == ("blocked", None, None)
    assert "выкладка подтверждена" in card.note and (body or words.ASKED).rpartition(": ")[2] in card.note
    assert (await _steps(sqlite_db)).count("deployed") == 1
    assert await _question_status(sqlite_db, qid) == "open"
    assert await free_cards("main") == set()
    with pytest.raises(RuntimeError):
        await task_take.claim(room="main", task_id="t1", agent="claude", lease_seconds=900)
    assert (await _card(sqlite_db)).status == "blocked"

    await questions.answer(room="main", task_id="t1", qid=qid, text="Слева")
    assert await _question_status(sqlite_db, qid) == "answered"


async def test_dropped_pr_and_an_open_question_do_not_keep_the_deployed_card(sqlite_db, quick, monkeypatch) -> None:
    deploy = await _waits_for_deploy(sqlite_db, quick)
    second = await _next_pr(quick)
    deploy.update(status="completed", conclusion="cancelled")
    monkeypatch.setattr(flow, "STARTS", timedelta(0))
    await quick.tick()
    second.update(status="completed", conclusion="success")
    await quick.tick()
    assert quick.calls == ["merge", "merge undo"]
    qid = await _ask(sqlite_db)
    quick.deploy("success")
    await _ticks(quick, 2)
    card = await _card(sqlite_db)
    assert (card.status, card.lease_holder) == ("blocked", None)
    assert card.note.startswith(words.RETURN) and words.ASKED in card.note
    assert await _question_status(sqlite_db, qid) == "open"


@pytest.mark.parametrize("hold", ["owner", "holder", "handoff"])
async def test_a_pause_or_a_handoff_still_keeps_a_deployed_card_with_a_question(sqlite_db, quick, hold) -> None:
    await _waits_for_deploy(sqlite_db, quick)
    await _ask(sqlite_db)
    if hold == "handoff":
        async with sqlite_db() as s:
            await s.execute(update(RoomTaskRow).values(pending_handoff_to="dot"))
            await s.commit()
    else:
        await _record(sqlite_db, "paused", agent=hold, data={"by": hold})
    quick.deploy("success")
    await _ticks(quick, 2)
    assert (await _card(sqlite_db)).lease_holder == NAME and "deployed" not in await _steps(sqlite_db)


async def test_same_sha_submitted_again_after_a_return_is_a_new_hand_in(sqlite_db, hub) -> None:
    await _held(sqlite_db)
    await _submit()
    await _record(sqlite_db, "released", data={"status": "open"})
    await _record(sqlite_db, "claimed", fencing_token=1)
    hub.run("success")
    await hub.tick()
    assert (await _card(sqlite_db)).lease_holder == "claude"
    await _submit()
    await _ticks(hub, 2)
    assert hub.calls == ["merge"]


async def _next_pr(hub: Hub, conclusion: str | None = None) -> dict:
    """Прежний держатель сдаёт PR 8 со своим старым номером захвата. → его прогон CI."""
    hub.undo = _pull(8, UNDO)  # второй PR, который знает Hub
    answer = await qa_submit.hand_in(room="main", task_id="t1", agent="claude", fencing_token=1, repo="muai", pr=8, sha=UNDO)
    assert "все её PR" in answer["release"]
    return hub.run(conclusion, sha=UNDO, full=False)


async def _waits_for_deploy(db, quick: Hub) -> dict:
    await _handed(db)
    quick.run("success", full=False)
    await _ticks(quick, 2)
    run = quick.deploy(None)
    await quick.tick()
    return run


async def test_next_pr_is_released_in_the_same_card_which_closes_after_both(sqlite_db, quick) -> None:
    quick.pr["body"] = "- «Не закрывать: …» из описания любого PR карточки действует до конца."
    deploy = await _waits_for_deploy(sqlite_db, quick)
    second = await _next_pr(quick)
    deploy.update(status="completed", conclusion="success")
    await _ticks(quick, 3)
    card = await _card(sqlite_db)
    assert (card.lease_holder, card.status) == (NAME, "in_progress") and "Жду PR #8" in card.last_progress_text
    assert (await _steps(sqlite_db)).count("deployed") == 1
    second.update(status="completed", conclusion="success")
    await _ticks(quick, 3)
    assert (await _card(sqlite_db)).status == "done" and quick.calls == ["merge", "merge undo"]
    assert [e.data["pr"] for e in await _events(sqlite_db, "metadata_updated") if e.data.get("step") == "deployed"] == [7, 8]


@pytest.mark.parametrize("second_red", [False, True])
async def test_rest_named_by_the_first_pr_outlives_the_next_one(sqlite_db, quick, second_red) -> None:
    quick.pr["body"] = "- Не закрывать: замер на Acer"
    deploy = await _waits_for_deploy(sqlite_db, quick)
    second = await _next_pr(quick)
    deploy.update(status="completed", conclusion="success")
    await _ticks(quick, 2)
    second.update(status="completed", conclusion="failure" if second_red else "success")
    await _ticks(quick, 3)
    card = await _card(sqlite_db)
    assert card.status == ("open" if second_red else "blocked") and "сталось: замер на Acer" in card.note


async def test_pr_that_is_out_is_not_released_again(sqlite_db, quick) -> None:
    deploy = await _waits_for_deploy(sqlite_db, quick)
    second = await _next_pr(quick)
    deploy.update(status="completed", conclusion="success")
    await _ticks(quick, 2)
    await _submit()
    await _ticks(quick, 2)
    assert (await _steps(sqlite_db)).count("deployed") == 1
    second.update(status="completed", conclusion="success")
    await _ticks(quick, 3)
    assert (await _card(sqlite_db)).status == "done" and (await _steps(sqlite_db)).count("deployed") == 2


@pytest.mark.parametrize("fixed", [False, True])
async def test_red_next_pr_neither_stops_the_first_nor_closes_the_card(sqlite_db, quick, fixed) -> None:
    deploy = await _waits_for_deploy(sqlite_db, quick)
    second = await _next_pr(quick, "failure")
    await _ticks(quick, 2)
    assert (await _card(sqlite_db)).lease_holder == NAME
    async with sqlite_db() as s:
        assert (await pickup_returns(s, "main", "t1")).kept_for(utc_naive_now()) is None
    told = [m for m in await _messages(sqlite_db) if m.status == "request"]
    assert [m.to_agent for m in told] == ["claude"] and "PR #8: CI красный" in told[0].body
    if fixed:
        second.update(conclusion="success")
        await qa_submit.hand_in(room="main", task_id="t1", agent="claude", fencing_token=1, repo="muai", pr=8, sha=UNDO)
        await _ticks(quick, 2)
    deploy.update(status="completed", conclusion="success")
    await _ticks(quick, 2)
    card = await _card(sqlite_db)
    assert card.status == ("done" if fixed else "open")
    assert fixed or card.note.startswith(words.RETURN) and "PR #8" in card.note and MERGE in card.note


async def test_failure_of_the_first_pr_is_not_lost_when_the_next_one_is_out(sqlite_db, quick, monkeypatch) -> None:
    deploy = await _waits_for_deploy(sqlite_db, quick)
    second = await _next_pr(quick)
    deploy.update(status="completed", conclusion="cancelled")
    monkeypatch.setattr(flow, "STARTS", timedelta(0))
    await quick.tick()
    assert (await _card(sqlite_db)).lease_holder == NAME
    second.update(status="completed", conclusion="success")
    await quick.tick()
    quick.after("success")
    await quick.tick()
    card = await _card(sqlite_db)
    assert card.status == "open" and "PR #7: слит" in card.note and "выкладка не подтверждена" in card.note


@pytest.mark.parametrize("wrong", [{"agent": "codex"}, {"fencing_token": 2}])
async def test_only_the_former_holder_adds_a_pr(sqlite_db, quick, wrong) -> None:
    await _waits_for_deploy(sqlite_db, quick)
    with pytest.raises(StaleLease):
        await qa_submit.hand_in(**{"room": "main", "task_id": "t1", "agent": "claude", "fencing_token": 1, "repo": "muai",
                                  "pr": 8, "sha": UNDO, **wrong})


async def _closed(db, quick: Hub) -> None:
    (await _waits_for_deploy(db, quick)).update(status="completed", conclusion="success")
    await quick.tick()
    assert (await _card(db)).status == "done"


@pytest.mark.parametrize(("agent", "fence"), [("claude", 1), ("claude-duet", 2)])
async def test_card_closed_by_the_server_is_brought_back_with_a_reason(sqlite_db, quick, agent, fence) -> None:
    await _closed(sqlite_db, quick)
    back = await task_lifecycle.release(room="main", task_id="t1", agent=agent, fencing_token=fence, status="open",
                                        note="Остался замер на Acer")
    assert back["status"] == "open" and back["lease_holder"] is None
    assert (await _card(sqlite_db)).note == "Остался замер на Acer"
    await _ticks(quick, 2)
    assert (await _card(sqlite_db)).status == "open" and quick.calls == ["merge"]
    with pytest.raises(StaleLease):
        await task_lifecycle.release(room="main", task_id="t1", agent=agent, fencing_token=fence, status="open", note="Ещё раз")


@pytest.mark.parametrize("case", ["stranger", "old fence", "no reason", "done", "closed by an agent"])
async def test_what_is_not_brought_back(sqlite_db, quick, case) -> None:
    await _closed(sqlite_db, quick)
    if case == "closed by an agent":
        await _record(sqlite_db, "done", fencing_token=2)
    asked = {"agent": "claude", "fencing_token": 1, "status": "open", "note": "Остаток"}
    asked |= {"stranger": {"agent": "codex"}, "old fence": {"agent": "claude-duet", "fencing_token": 1},
              "no reason": {"note": None}, "done": {"status": "done"}}.get(case, {})
    with pytest.raises(StaleLease):
        await task_lifecycle.release(room="main", task_id="t1", **asked)
    assert (await _card(sqlite_db)).status == "done"


async def _closed_by_pm_after_partial_release(db, quick: Hub) -> dict[str, RoomTaskEventRow]:
    quick.pr["body"] = "Не закрывать: нужен замер эталона"
    (await _waits_for_deploy(db, quick)).update(status="completed", conclusion="success")
    await quick.tick()
    (block,) = await _events(db, "released")
    assert (block.agent, block.data["status"]) == (NAME, "blocked")
    async with db() as s:
        row = await s.get(RoomTaskRow, ("main", "t1"))
        await pm_finished.complete(s, row, block.id, "Старое подтверждение пути", row.note)
        await s.commit()
    (done,) = await _events(db, "done")
    deployed, decision = (await _events(db, "metadata_updated"))[-2:]
    return {"deployed": deployed, "block": block, "decision": decision, "done": done}


@pytest.mark.parametrize(("agent", "fence"), [("claude", 1), ("claude-duet", 2)])
async def test_reopen_the_exact_pm_closure_of_a_partial_release(sqlite_db, quick, agent, fence) -> None:
    await _closed_by_pm_after_partial_release(sqlite_db, quick)
    assert (await _card(sqlite_db)).status == "done"
    back = await task_lifecycle.release(room="main", task_id="t1", agent=agent, fencing_token=fence,
                                        status="open", note="Нужен замер эталона")
    assert back["status"] == "open" and back["lease_holder"] is None
    assert back["note"] == "Нужен замер эталона"
    await quick.tick()
    assert quick.calls == ["merge"]


@pytest.mark.parametrize(("event", "changes"), [
    pytest.param("done", {"agent": "claude", "source_kind": AGENT}, id="manual-done"),
    pytest.param("done", {"source_kind": HUMAN}, id="owner-done"),
    pytest.param("done", {"fencing_token": 1}, id="older-close"),
    pytest.param("decision", {"source_kind": AGENT}, id="not-a-pm-service-event"),
    pytest.param("decision", {"data": {"action": "pm_finished", "block": 9999}}, id="different-block"),
    pytest.param("block", {"fencing_token": 1}, id="older-block"),
    pytest.param("deployed", {"fencing_token": 1}, id="older-deploy"),
    pytest.param("deployed", {"data": {"deploy": None}}, id="no-deploy-receipt"),
])
async def test_other_closures_cannot_reopen_as_pm_release(sqlite_db, quick, event, changes) -> None:
    events = await _closed_by_pm_after_partial_release(sqlite_db, quick)
    async with sqlite_db() as s:
        row = await s.get(RoomTaskEventRow, events[event].id)
        for key, value in changes.items():
            setattr(row, key, row.data | value if key == "data" else value)
        await s.commit()
    with pytest.raises(StaleLease):
        await task_lifecycle.release(room="main", task_id="t1", agent="claude", fencing_token=1,
                                     status="open", note="Нужен замер эталона")
    assert (await _card(sqlite_db)).status == "done"


@pytest.mark.parametrize(("agent", "fence"), [("codex", 1), ("claude", 2), ("claude-duet", 1)])
async def test_pm_release_does_not_grant_more_authority(sqlite_db, quick, agent, fence) -> None:
    await _closed_by_pm_after_partial_release(sqlite_db, quick)
    with pytest.raises(StaleLease):
        await task_lifecycle.release(room="main", task_id="t1", agent=agent, fencing_token=fence,
                                     status="open", note="Нужен замер эталона")
    assert (await _card(sqlite_db)).status == "done"


async def test_one_pr_closes_all_its_cards_and_the_rest_is_kept(sqlite_db, hub) -> None:
    await _handed(sqlite_db)
    await _handed(sqlite_db, "t2", progress="Не закрывать: вторая часть про отчёт")
    hub.run("success")
    await _ticks(hub, 2)
    hub.deploy("success")
    await hub.tick()
    first, second = await _card(sqlite_db), await _card(sqlite_db, "t2")
    assert first.status == "done" and hub.calls == ["merge"]
    assert second.status == "blocked" and "вторая часть про отчёт" in second.note and second.lease_holder is None


@pytest.mark.parametrize("ours", ["none", "cancelled", "failure"])
async def test_newer_deploy_that_contains_the_merge_is_waited_for_and_counts(sqlite_db, hub, ours) -> None:
    hub.deploy("success", OLD)  # на проде до слияния
    await _handed(sqlite_db)
    hub.run("success")
    await _ticks(hub, 2)
    if ours != "none":
        hub.deploy(ours)
    run = hub.deploy(None, LATER)
    await hub.tick()
    assert (await _card(sqlite_db)).lease_holder == NAME
    run.update(status="completed", conclusion="success")
    await hub.tick()
    assert (await _card(sqlite_db)).status == "done" and hub.calls == ["merge"]


async def test_released_card_does_not_keep_its_files(sqlite_db, hub) -> None:
    await _handed(sqlite_db)
    async with sqlite_db() as s:
        assert len(await in_work(s, "main", utc_naive_now(), "muai")) == 1
    await hub.tick()
    async with sqlite_db() as s:
        assert await in_work(s, "main", utc_naive_now(), "muai") == []


async def test_server_developer_card_is_taken_from_the_queue_and_returned_for_rework(
        sqlite_db, pickup, github, monkeypatch) -> None:  # noqa: F811
    await _handed_in(sqlite_db)
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).values(project="muai"))
        await s.commit()
    github.ci("success")
    await _ci_pass(github)
    assert await _messages(sqlite_db) == []
    await hand_in.sweep()
    card = await _card(sqlite_db)
    assert card.lease_holder == NAME and card.status == "in_progress"
    (release,) = await cards.releases()
    assert (release.rule.repo, release.pr) == ("muai", 833) and release.ours
    await steps.back(release, "CI красный")
    card = await _card(sqlite_db)
    assert card.status == "open" and card.lease_holder is None
    async with sqlite_db() as s:
        past = await pickup_returns(s, "main", "t1")
    assert past.rework and past.reworks == 1 and "CI красный" in past.remarks[0]
    assert await _events(sqlite_db, "qa_submitted") == []


async def test_server_developer_card_without_a_ci_wait_is_taken_once(
        sqlite_db, pickup, github, monkeypatch) -> None:  # noqa: F811
    async def opened(*_) -> broker_pr.PullRequest:
        return broker_pr.PullRequest("https://github.com/zapleoceo/Webworms/pull/833")

    monkeypatch.setattr(broker_runs, "open_pull_request", opened)
    await _handed_in(sqlite_db)
    card = await _card(sqlite_db)
    assert card.status == "blocked" and card.waiting_reason is None and await _messages(sqlite_db) == []
    await hand_in.sweep()
    (release,) = await cards.releases()
    assert (release.rule.repo, release.pr) == ("Webworms", 833)
    await cards.finish(release.ours[0], merge=MERGE, said="готово", pull_body="Не закрывать: вторая часть")
    await hand_in.sweep()
    card = await _card(sqlite_db)
    assert card.status == "blocked" and card.lease_holder is None and "вторая часть" in card.note


@pytest.mark.parametrize("previous_pr", [833, 832])
async def test_broker_sweep_skips_deployed_pr_and_accepts_next_pr(
        sqlite_db, pickup, github, monkeypatch, previous_pr) -> None:  # noqa: F811
    async def opened(*_) -> broker_pr.PullRequest:
        return broker_pr.PullRequest("https://github.com/zapleoceo/Webworms/pull/833")

    monkeypatch.setattr(broker_runs, "open_pull_request", opened)
    await _handed_in(sqlite_db)
    await _record(sqlite_db, "metadata_updated", agent=NAME, source_kind="service",
                  data={"action": "auto_release", "step": "deployed", "repo": "Webworms", "pr": previous_pr,
                        "merge": MERGE, "deploy": None, "rest": "Вторая часть"})

    await hand_in.sweep()

    releases = await cards.releases()
    if previous_pr == 833:
        assert releases == []
        card = await _card(sqlite_db)
        assert card.status == "blocked" and card.lease_holder is None
    else:
        (release,) = releases
        assert (release.rule.repo, release.pr) == ("Webworms", 833)
        assert release.ours


@pytest.mark.parametrize("holder", [None, "claude", "broker-claude"])
async def test_every_other_lease_keeps_its_files_as_before(sqlite_db, holder) -> None:
    await _handed(sqlite_db)
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).values(lease_holder=holder))
        await s.commit()
        assert [row.task_id for row in await in_work(s, "main", utc_naive_now(), "muai")] == ["t1"]


async def test_owner_never_gets_technical_words() -> None:
    assert words.result(["Итог для владельца: Слит PR 12"], "Счётчик писем") == "Выпущено и работает: Счётчик писем."
    assert words.result([], "PR 12: fix") == words.PLAIN


async def test_every_known_repository_is_released() -> None:
    for repo, rule in RULES.items():
        assert rule_for(repo, 23) == rule
    assert rule_for("unknown", 1) is None
    assert rule_for(None, None) is None


@pytest.mark.parametrize("repo", ["academy", "muai"])
async def test_documentation_hand_in_reaches_done_without_a_person(
        sqlite_db, hub, repo) -> None:
    from vera_shared.office.executors.broker_instructions import review_notice

    hub = Hub(repo)
    filename = "vera3/docs/conventions.md" if repo == "muai" else "docs/release.md"
    compare = httpx.MockTransport(lambda _: httpx.Response(200, json={"files": [{"filename": filename}]}))
    async with httpx.AsyncClient(transport=compare) as client:
        notice = await review_notice(client, "https://api.github.com/repos/zapleoceo/" + repo,
                                     {"base_sha": OLD, "head_sha": SHA})
    assert notice is None
    hub.files = [filename]
    await _held(sqlite_db, project=repo)
    result = await qa_submit.hand_in(room="main", task_id="t1", agent="claude", fencing_token=1,
                                    repo=repo, pr=7, sha=SHA)
    assert result["status"] == "qa_not_required"
    if repo == "academy":
        run = hub.run(None)
        await _ticks(hub, 2)
        assert hub.calls == []
        run.update(status="completed", conclusion="success")
    await _ticks(hub, 4)
    card = await _card(sqlite_db)
    assert card.status == "done" and hub.calls == ["merge"]
    assert await _steps(sqlite_db) == ["merging", "merged", "deployed"]
    assert await _events(sqlite_db, "qa_submitted") == []
    assert not [m for m in await _messages(sqlite_db) if m.message_id.startswith("office-release:")]


async def test_legacy_direct_academy_submission_is_recovered_without_a_recipient(
        sqlite_db, pickup, github, monkeypatch) -> None:  # noqa: F811
    async def opened(*_) -> broker_pr.PullRequest:
        return broker_pr.PullRequest("https://github.com/zapleoceo/academy/pull/833")

    monkeypatch.setattr(broker_runs, "open_pull_request", opened)
    await _handed_in(sqlite_db)
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).values(project="academy", note="Выпуск никому не передан: ноутбук выключен"))
        await s.commit()
    await hand_in.sweep()
    await hand_in.sweep()
    (release,) = await cards.releases()
    assert release.rule.repo == "academy" and release.pr == 833 and release.ours
    assert len(await _events(sqlite_db, "claimed")) == 2


@pytest.mark.parametrize("project", ["muai", "vera", "вера", "Office"])
async def test_project_aliases_submit_the_same_repository(sqlite_db, project) -> None:
    await _held(sqlite_db, project=project)
    result = await _submit()
    assert result["status"] == "qa_not_required"
    (release,) = await cards.releases()
    assert release.rule.repo == "muai" and release.pr == 7


async def test_conflict_after_merge_refusal_returns_in_the_same_tick(sqlite_db, hub) -> None:
    await _handed(sqlite_db)
    await hub.tick()
    hub.run("success")
    merge = hub._merge

    def conflict(pull: dict, sent: dict) -> httpx.Response:
        hub.merge_answer = 405
        pull["mergeable"] = False
        return merge(pull, sent)

    hub._merge = conflict
    await hub.tick()
    card = await _card(sqlite_db)
    assert card.status == "open" and card.waiting_until is None
    assert "конфликтует с master" in card.note
    assert hub.calls == ["merge"]
