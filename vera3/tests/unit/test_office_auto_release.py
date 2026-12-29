"""Выпуск после ОТК без человека: слияние, выкладка, закрытие карточки и возврат на каждом отказе."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select, update
from test_office_broker_ci import (  # noqa: F401
    PRINCIPAL,
    _handed_in,
    env,
    github,
    pickup,
)
from test_office_broker_ci import _look as _ci_pass
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.office.auto_release import NAME, flow, hand_in, loop, words
from vera_shared.office.auto_release.config import ENV, rule_for
from vera_shared.office.executors import broker_pr
from vera_shared.office.executors.broker_returns import pickup_returns
from vera_shared.office.files_in_work import in_work
from vera_shared.room import qa
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio

SHA, MERGE, TREE, OLD = "a" * 40, "d" * 40, "e" * 40, "f" * 40
TIP = "c" * 40


def _iso(shift: float = 0) -> str:
    return (datetime.now(UTC) + timedelta(seconds=shift)).isoformat()


class Hub:
    """Один PR, основная ветка, прогоны CI и выкладки. Полный прогон появляется после снятия черновика."""

    def __init__(self, repo: str = "muai", branch: str = "master", ci: str = "deploy", deploy: str = "deploy") -> None:
        self.repo, self.branch, self.ci, self.deploy = repo, branch, ci, deploy
        self.head, self.tip = SHA, TIP
        self.state, self.draft, self.merged, self.mergeable = "open", False, False, True
        self.body, self.merge_answer = "", 200
        self.merge_base, self.merge_tree, self.target = TIP, TREE, branch
        self.since = ["later.py"]
        self.runs: list[dict] = []
        self.artifacts: dict[int, list[str]] = {}
        self.calls: list[str] = []
        self.next_run: str | None = "success"

    def run(self, conclusion: str | None, *, event: str = "pull_request", sha: str = SHA, base: str | None = None,
            full: bool = True, shift: float = 0) -> dict:
        number = len(self.runs) + 1
        kind = self.ci if event == "pull_request" else self.deploy
        run = {"id": number, "run_number": number, "run_attempt": 1, "event": event, "head_sha": sha,
               "status": "completed" if conclusion else "in_progress", "conclusion": conclusion,
               "path": f".github/workflows/{kind}.yml", "created_at": _iso(shift),
               "run_started_at": _iso(shift + number), "html_url": f"https://ci/{number}"}
        self.runs.append(run)
        names = [f"qa-checkout-1-{'9' * 40}-{base or self.tip}-{sha}-{TREE}"]
        self.artifacts[number] = [*names, *([f"tested-tree-{TREE}-no-browser"] if full else [])]
        return run

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        if path == "/graphql":
            query = json.loads(request.content)["query"]
            self.draft = "convertPullRequestToDraft" in query
            self.calls.append("draft" if self.draft else "ready")
            if not self.draft and self.next_run != "nothing":
                self.run(self.next_run)
            return httpx.Response(200, json={"data": {}})
        path = path.removeprefix(f"/repos/zapleoceo/{self.repo}/")
        if path == "pulls/7/merge":
            assert json.loads(request.content) == {"sha": SHA, "merge_method": "merge"}
            self.calls.append("merge")
            if self.merge_answer != 200:
                return httpx.Response(self.merge_answer, json={"message": "Resource not accessible by token"
                                                               if self.merge_answer == 403 else "Not mergeable"})
            self.merged, self.state = True, "closed"
            return httpx.Response(200, json={"sha": MERGE, "merged": True})
        if path == "pulls/7" and method == "GET":
            return httpx.Response(200, json=self.pull())
        if path == f"git/ref/heads/{self.branch}":
            return httpx.Response(200, json={"object": {"sha": self.tip}})
        if path.startswith("git/commits/"):
            assert path.endswith(MERGE), path
            return httpx.Response(200, json={"sha": MERGE, "tree": {"sha": self.merge_tree},
                                             "parents": [{"sha": self.merge_base}, {"sha": self.head}]})
        if path == "actions/runs":
            asked = request.url.params
            rows = [r for r in self.runs if (r["event"] == "pull_request" and r["head_sha"] == asked["head_sha"]
                                             if "head_sha" in asked else r["event"] != "pull_request")]
            return httpx.Response(200, json={"workflow_runs": rows})
        if path.endswith("/artifacts"):
            number = int(path.split("/")[2])
            return httpx.Response(200, json={"artifacts": [
                {"name": name, "expired": False, "workflow_run": {"id": number, "head_sha": SHA}}
                for name in self.artifacts[number]]})
        if path.startswith("compare/"):
            names = self.since if path.startswith(f"compare/{MERGE}...") else ["menu.py"]
            status = "behind" if path.endswith(f"...{OLD}") else "ahead"
            return httpx.Response(200, json={"status": status, "files": [{"filename": name} for name in names]})
        assert path.endswith("/jobs"), path
        failed = next(r for r in self.runs if r["id"] == int(path.split("/")[2]))["conclusion"] != "success"
        return httpx.Response(200, json={"jobs": [
            {"id": 1, "name": "deploy", "conclusion": "cancelled" if failed else "success"}]})

    def pull(self) -> dict:
        return {"number": 7, "node_id": "PR_7", "state": self.state, "draft": self.draft, "merged": self.merged,
                "mergeable": self.mergeable, "merge_commit_sha": MERGE, "merged_at": _iso(-60), "body": self.body,
                "head": {"sha": self.head}, "base": {"ref": self.target}}

    async def tick(self) -> None:
        await loop.tick(httpx.MockTransport(self))


@pytest.fixture
def hub(sqlite_db, monkeypatch, tmp_path) -> Hub:
    token = tmp_path / "release-token"
    token.write_text("t0ken", encoding="utf-8")
    monkeypatch.setenv(broker_pr.TOKEN_FILE_ENV, str(token))
    monkeypatch.setenv(ENV, "muai")
    return Hub()


async def _passed(db, task_id: str = "t1", *, repo: str = "muai", project: str = "muai", title: str = "Правка меню",
                  holder: str = "claude", progress: str | None = None) -> None:
    now = utc_naive_now()
    async with db() as s:
        s.add(RoomTaskRow(room="main", task_id=task_id, title=title, created_by="dima", status="in_progress",
                          fencing_token=1, paths=[], project=project, auto_pickup=True, lease_holder=holder,
                          lease_until=now + timedelta(hours=1), created_at=now))
        await s.flush()
        if progress:
            await record_event(s, room="main", task_id=task_id, kind="progress", agent=holder, text=progress)
        await record_event(s, room="main", task_id=task_id, kind="qa_passed", agent=qa.WORKER, fencing_token=1, data={
            "repo": repo, "pr": 7, "sha": SHA, "project": project, "developer": holder, "ci": 5, "tree": TREE,
            "base": TIP, "review": "Верно", "reviewer": qa.WORKER})
        await s.commit()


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


async def test_accepted_pr_is_merged_deployed_and_closed(sqlite_db, hub) -> None:
    await _passed(sqlite_db, progress="Готово.\nИтог для владельца: Меню открывается с первого нажатия.")
    await hub.tick()
    card = await _card(sqlite_db)
    assert card.lease_holder == NAME and card.fencing_token == 2 and hub.calls == []
    assert [m.to_agent for m in await _messages(sqlite_db)] == ["claude"]
    await _ticks(hub, 2)  # полный прогон, затем слияние
    assert hub.calls == ["draft", "ready", "merge"]
    await hub.tick()
    assert (await _card(sqlite_db)).status == "in_progress"  # выкладки ещё нет
    hub.run("success", event="push", sha=MERGE)
    await hub.tick()
    assert (await _card(sqlite_db)).status == "done"
    (done,), (out,) = await _events(sqlite_db, "done"), await _events(sqlite_db, "qa_deployed")
    assert done.data["owner_result"] == "Меню открывается с первого нажатия."
    assert out.data["merge"] == MERGE and out.data["deploy"] == 2
    await hub.tick()
    assert hub.calls.count("merge") == 1


async def test_ready_full_run_on_current_master_is_not_repeated(sqlite_db, hub) -> None:
    await _passed(sqlite_db)
    hub.run("success")
    await _ticks(hub, 2)
    assert hub.calls == ["merge"]


@pytest.mark.parametrize("stale", ["short", "old_base"])
async def test_short_run_or_moved_master_needs_a_new_full_run(sqlite_db, hub, stale) -> None:
    await _passed(sqlite_db)
    hub.run("success", full=stale != "short", base=OLD if stale == "old_base" else None)
    await _ticks(hub, 2)
    assert hub.calls == ["draft", "ready"]


@pytest.mark.parametrize("case", ["red", "conflict", "moved", "closed", "deploy_failed", "no_deploy", "refused",
                                  "cancelled", "retargeted", "other_merged", "moved_base", "other_tree", "reverted",
                                  "too_many_files"])
async def test_every_refusal_returns_the_card_with_a_reason(sqlite_db, hub, monkeypatch, case) -> None:
    await _passed(sqlite_db)
    await hub.tick()
    said = {"red": "красный", "conflict": "конфликт", "moved": "новый коммит", "closed": "закрыт без слияния",
            "deploy_failed": "выкладка не прошла", "no_deploy": "выкладка не началась", "refused": "отказался слить",
            "cancelled": "не дал итога", "retargeted": "направлен в dev", "other_merged": "ОТК принял",
            "moved_base": "проверял не этот код", "other_tree": "проверял не этот код",
            "reverted": "изменены или отменены", "too_many_files": "изменены или отменены"}[case]
    if case in ("red", "cancelled"):
        hub.next_run = "failure" if case == "red" else "cancelled"
    elif case == "conflict":
        hub.mergeable = False
    elif case == "moved":
        hub.head = OLD
    elif case == "closed":
        hub.state = "closed"
    elif case == "refused":
        hub.merge_answer = 405
    elif case == "deploy_failed":
        hub.run("failure", event="push", sha=MERGE)
    elif case == "retargeted":
        hub.target = "dev"
    elif case == "other_merged":  # человек дописал и слил сам, пока карточка у сервера
        hub.head, hub.merged, hub.state = OLD, True, "closed"
        hub.run("success", event="push", sha=MERGE)
    elif case in ("moved_base", "other_tree"):
        hub.merge_base, hub.merge_tree = (OLD, TREE) if case == "moved_base" else (TIP, OLD)
        hub.run("success", event="push", sha=MERGE)
    elif case in ("reverted", "too_many_files"):
        hub.since = ["menu.py"] if case == "reverted" else [f"{n}.py" for n in range(300)]
        hub.run("success", event="push", sha="7" * 40)
    else:
        monkeypatch.setattr(flow, "STARTS", timedelta(0))
    await _ticks(hub, 8)
    card = await _card(sqlite_db)
    assert card.status == "open" and card.lease_holder is None
    assert card.note.startswith(words.RETURN) and said in card.note
    back = (await _messages(sqlite_db))[-1]
    assert back.to_agent == "claude" and back.status == "request" and said in back.body
    assert (await _events(sqlite_db, "qa_rejected"))[-1].data.get("review") is None
    assert hub.calls.count("merge") == {
        "deploy_failed": 1, "no_deploy": 1, "moved_base": 1, "other_tree": 1, "reverted": 1, "too_many_files": 1,
        "refused": flow.MAX_REFUSED}.get(case, 0)


@pytest.mark.parametrize("intact", [False, True])
async def test_a_package_merged_by_someone_else_closes_the_card_only_with_the_tested_tree(
        sqlite_db, hub, intact) -> None:
    """GitHub помечает PR слитым и тогда, когда пакет убрал его код."""
    await _passed(sqlite_db)
    hub.run("success")
    await hub.tick()  # карточка уже у сервера, сам он ещё не сливал
    hub.merged, hub.state, hub.merge_tree = True, "closed", TREE if intact else OLD
    hub.run("success", event="push", sha=MERGE)
    await hub.tick()
    card = await _card(sqlite_db)
    assert hub.calls == [] and card.lease_holder is None
    assert card.status == ("done" if intact else "open")
    assert intact or "проверял не этот код" in card.note
    assert bool(await _events(sqlite_db, "qa_deployed")) is intact


async def test_missing_right_keeps_the_card_and_is_told_once(sqlite_db, hub) -> None:
    await _passed(sqlite_db)
    hub.run("success")
    hub.merge_answer = 403
    await _ticks(hub, 4)
    assert (await _card(sqlite_db)).lease_holder == NAME
    assert len([m for m in await _messages(sqlite_db) if "Contents" in m.body]) == 1


async def test_owner_pause_stops_the_merge(sqlite_db, hub) -> None:
    await _passed(sqlite_db)
    hub.run("success")
    await hub.tick()
    async with sqlite_db() as s:
        await record_event(s, room="main", task_id="t1", kind="paused", agent="owner", data={"by": "owner"},
                           source_kind="human")
        await s.commit()
    await _ticks(hub, 2)
    assert hub.calls == [] and (await _card(sqlite_db)).lease_holder == NAME


@pytest.mark.parametrize("case", ["off", "other_repo", "other_pr", "merged_by_hand"])
async def test_what_the_server_does_not_release(sqlite_db, hub, monkeypatch, case) -> None:
    await _passed(sqlite_db)
    hub.run("success")
    if case in ("off", "other_repo", "other_pr"):
        monkeypatch.setenv(ENV, {"off": "", "other_repo": "AIbroker", "other_pr": "muai#8"}[case])
    else:
        hub.merged, hub.state = True, "closed"
    await _ticks(hub, 3)
    card = await _card(sqlite_db)
    assert card.lease_holder == "claude" and card.fencing_token == 1 and hub.calls == []


async def test_one_pr_closes_all_its_cards_and_the_rest_is_kept(sqlite_db, hub) -> None:
    await _passed(sqlite_db)
    await _passed(sqlite_db, "t2", progress="Не закрывать: вторая часть про отчёт")
    hub.run("success")
    await _ticks(hub, 2)
    hub.run("success", event="push", sha=MERGE)
    await hub.tick()
    first, second = await _card(sqlite_db), await _card(sqlite_db, "t2")
    assert first.status == "done" and hub.calls == ["merge"]
    assert second.status == "blocked" and "вторая часть про отчёт" in second.note and second.lease_holder is None


async def test_newer_deploy_that_contains_the_merge_counts(sqlite_db, hub) -> None:
    await _passed(sqlite_db)
    hub.run("success")
    await _ticks(hub, 2)
    hub.run("cancelled", event="push", sha=MERGE)
    hub.run("success", event="push", sha="7" * 40)
    await hub.tick()
    assert (await _card(sqlite_db)).status == "done"


@pytest.mark.parametrize(("later", "since", "status"), [
    ("7" * 40, "menu.py", "open"), ("7" * 40, "later.py", "done"), (OLD, "later.py", "open")])
async def test_card_is_judged_by_what_is_on_prod_now_not_by_its_own_past_deploy(
        sqlite_db, hub, later, since, status) -> None:
    await _passed(sqlite_db)
    hub.run("success")
    await _ticks(hub, 2)
    hub.since = [since]
    hub.run("success", event="push", sha=MERGE)
    hub.run("success", event="push", sha=later)  # правка поверх, чужие файлы или прежняя версия
    await hub.tick()
    card = await _card(sqlite_db)
    assert card.status == status
    assert status == "done" or "изменены или отменены" in card.note


@pytest.mark.parametrize("ours", ["none", "failed"])
async def test_deploy_in_progress_is_waited_for(sqlite_db, hub, ours) -> None:
    await _passed(sqlite_db)
    hub.run("success", event="push", sha=OLD)  # прежняя версия, на проде до слияния
    hub.run("success")
    await _ticks(hub, 2)
    if ours == "failed":
        hub.run("cancelled", event="push", sha=MERGE)
    run = hub.run(None, event="push", sha="7" * 40)
    await hub.tick()
    assert (await _card(sqlite_db)).lease_holder == NAME
    run.update(status="completed", conclusion="success")
    await hub.tick()
    assert (await _card(sqlite_db)).status == "done"


async def test_released_card_does_not_keep_its_files(sqlite_db, hub) -> None:
    await _passed(sqlite_db)
    async with sqlite_db() as s:
        assert len(await in_work(s, "main", utc_naive_now(), "muai")) == 1
    await hub.tick()
    async with sqlite_db() as s:
        assert await in_work(s, "main", utc_naive_now(), "muai") == []


async def test_server_developer_card_goes_to_qa_without_a_person(
        sqlite_db, pickup, github, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setenv(ENV, "muai")
    await _handed_in(sqlite_db)
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).values(project="muai"))
        await s.commit()
    github.ci("success")
    await _ci_pass(github)
    assert await _messages(sqlite_db) == []
    await hand_in.sweep()
    card, (sent,) = await _card(sqlite_db), await _events(sqlite_db, "qa_submitted")
    assert card.lease_holder == NAME and card.status == "in_progress"
    assert (sent.data["repo"], sent.data["pr"], sent.data["sha"]) == ("muai", 833, SHA)
    await hand_in.sweep()
    assert len(await _events(sqlite_db, "qa_submitted")) == 1
    async with sqlite_db() as s:
        await record_event(s, room="main", task_id="t1", kind="qa_rejected", agent=qa.WORKER,
                           fencing_token=card.fencing_token, text="ОТК: нет теста",
                           data={**sent.data, "review": "Добавьте тест"})
        await s.commit()
    await hand_in.sweep()
    card = await _card(sqlite_db)
    assert card.status == "open" and card.lease_holder is None and "нет теста" in card.note
    async with sqlite_db() as s:
        past = await pickup_returns(s, "main", "t1")
    assert past.rework and past.reworks == 1 and past.remarks == ("Добавьте тест",)


@pytest.mark.parametrize("value", ["", None])
async def test_empty_switch_touches_neither_the_base_nor_github(monkeypatch, value) -> None:
    monkeypatch.delenv(ENV, raising=False)
    if value is not None:
        monkeypatch.setenv(ENV, value)
    touched = []

    async def slept(_: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(loop, "get_engine", lambda: touched.append("base"))
    monkeypatch.setattr(loop, "_token", lambda: touched.append("token"))
    monkeypatch.setattr(loop.asyncio, "sleep", slept)
    with pytest.raises(asyncio.CancelledError):
        await loop.run_forever()
    await loop.tick()
    assert touched == []


@pytest.mark.parametrize("holder", [None, "claude", "broker-claude"])
async def test_every_other_lease_keeps_its_files_as_before(sqlite_db, holder) -> None:
    await _passed(sqlite_db)
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).values(lease_holder=holder))
        await s.commit()
        assert [row.task_id for row in await in_work(s, "main", utc_naive_now(), "muai")] == ["t1"]


async def test_switch_names_repositories_and_single_prs(monkeypatch) -> None:
    monkeypatch.setenv(ENV, "sniffer#320, muai, chess, sim, AIbroker#x")
    assert rule_for("muai", 1) and rule_for("sniffer", 320)
    assert not (rule_for("sim", 321) or rule_for("chess", 1) or rule_for("AIbroker", 1) or rule_for(None, None))


async def test_owner_never_gets_technical_words() -> None:
    assert words.result(["Итог для владельца: Слит PR 12"], "Счётчик писем") == "Выпущено и работает: Счётчик писем."
    assert words.result([], "PR 12: fix") == words.PLAIN
