"""ОТК as an engine role: when it starts, what the model reads, when a verdict exists."""
from __future__ import annotations

import json

import pytest
from dashboard.console import office_qa as role
from dashboard.console.department.roles import Answer
from office_qa_legacy import legacy_review  # noqa: F401
from vera_shared.room import (
    qa,
    qa_queue,
    qa_source,
    qa_submit,
    qa_take,
    qa_verdict,
    tasks,
)
from vera_shared.room.task_events import record_event

SHA, BASE, TREE = "a" * 40, "b" * 40, "c" * 40
REPO = {"full_name": "zapleoceo/muai"}
ITEM = {"room": "main", "task_id": "code", "repo": "muai", "pr": 7, "sha": SHA, "developer": "dot"}
CHOICE = {"provider": "claude-sub", "model": "claude-sonnet-5-5"}


def pull(files=1, **changes):
    return {"state": "open", "draft": False, "changed_files": files, "base": {"ref": "master", "sha": BASE, "repo": REPO},
            "head": {"sha": SHA, "repo": REPO}, **changes}


def run(**changes):
    if changes.get("run_attempt", 1) > 1:
        changes.setdefault("run_started_at", "2026-12-27T15:43:27Z")
    return {"id": 29, "run_number": 5, "run_attempt": 1, "head_sha": SHA, "head_repository": REPO,
            "event": "pull_request", "path": ".github/workflows/deploy.yml", "status": "completed",
            "pull_requests": [{"number": 7, "head": {"sha": SHA}, "base": {"sha": BASE}}],
            "conclusion": "success", "head_commit": {"tree_id": TREE}, **changes}


def file(name, lines=1, body="+x"):
    return (f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n"
            + "".join(f"@@ -{n} +{n} @@\n{body}{n}\n" for n in range(lines)))


def answer(approved=True, reason="Проверено", **job):
    body = {"model_served": CHOICE["model"], "route": {"queue": "agent.office.qa", "version": 1, "chosen": CHOICE}}
    return Answer(json.dumps({"approved": approved, "reason": reason}), body | job)


def read_all(memo, diff, answers):
    asked = []
    for reply in answers:
        assert role.verdict(memo) is None
        asked.append(role.request(memo, diff, "Цель", "Правила"))
        memo = role.accept(asked[-1].memo, reply)
    return memo, [json.loads(q.messages[1]["content"]) for q in asked]


@pytest.mark.parametrize(("runs", "state"), [
    ([run(pull_requests=[])], "wait"),
    ([run(pull_requests=[{"number": 8, "head": {"sha": SHA}, "base": {"sha": BASE}}])], "wait"),
    ([run(head_commit={})], "wait"),
    ([run()], "go"), ([], "wait"), ([run(status="in_progress", conclusion=None)], "wait"),
    ([run(conclusion="failure")], "wait"), ([run(conclusion="cancelled")], "wait"),
    ([run(head_sha=BASE)], "wait"), ([run(event="push")], "wait"),
    ([run(path=".github/workflows/docs.yml")], "wait"), ([run(head_repository={"full_name": "fork/muai"})], "wait"),
    ([run(conclusion="failure"), run(id=30, run_attempt=2)], "go"),
    ([run(run_number=6, conclusion="failure"), run()], "wait"),
])
def test_review_starts_only_on_green_ci_of_the_exact_sha(runs, state):
    assert role.readiness(ITEM, pull(), runs)[0] == state


@pytest.mark.parametrize(("repo", "workflow"), [("muai", "deploy"), ("AIbroker", "deploy"), ("sniffer", "quality")])
def test_ci_of_a_pull_request_to_master_is_known_for_every_project(repo, workflow):
    own = {"full_name": f"zapleoceo/{repo}"}
    green = run(path=f".github/workflows/{workflow}.yml", head_repository=own)
    side = run(id=30, run_number=9, path=".github/workflows/ci.yml", head_repository=own)
    assert qa_source.latest_run({"repo": repo, "sha": SHA}, [side, green]) == green


@pytest.mark.parametrize("changes", [{"head": {"sha": BASE, "repo": REPO}}, {"state": "closed"},
                                     {"head": {"sha": SHA, "repo": {"full_name": "fork/muai"}}}])
def test_another_revision_is_stale(changes):
    assert role.readiness(ITEM, pull(**changes), [run()])[0] == "stale"


def test_newer_unlinked_run_is_not_replaced_by_older_linked_success():
    assert qa_source.latest_linked_run(ITEM, [run(), run(id=30, run_number=6, pull_requests=[])]) is None
    assert qa_source.latest_linked_run(ITEM, [run(), run(id=30, run_number=6,
        pull_requests=[{"number": 8, "head": {"sha": SHA}}])]) == run()


def test_a_draft_is_an_ordinary_revision():
    assert role.readiness(ITEM, pull(draft=True), [run()])[0] == "go"


def test_a_run_that_lost_its_link_belongs_to_the_merged_pull_by_branch():
    landed = pull(state="closed", merged=True, head={"sha": SHA, "repo": REPO, "ref": "topic"})
    bare = run(pull_requests=[], head_branch="topic")
    assert qa_source.landed_run(ITEM, landed, [bare]) == bare
    assert qa_source.landed_run(ITEM, landed, [run(pull_requests=[], head_branch="release")]) is None
    assert qa_source.landed_run(ITEM, {**landed, "merged": False, "state": "open"}, [bare]) is None
    foreign = run(pull_requests=[{"number": 8, "head": {"sha": SHA}}], head_branch="topic")
    assert qa_source.landed_run(ITEM, landed, [foreign]) is None


def test_author_never_reviews_own_work():
    assert role.readiness({**ITEM, "developer": qa.WORKER}, pull(), [run()])[0] == "stale"


def test_one_event_per_card_and_sha():
    key, payload = role.event({**ITEM, "revision": 12})
    assert role.event({**ITEM, "revision": 40, "developer": "codex"}) == (key, payload)
    assert role.event({**ITEM, "sha": BASE})[0] != key and SHA in key


@pytest.mark.parametrize("size", [40, 97, 500, 60_000])
def test_parts_joined_are_the_exact_diff(size):
    diff = file("a.py", 30) + file("b (1).py") + file("w.js", body="+" + "я" * 300) + "\\ No newline at end of file"
    parts = role.split(diff, 3, size)
    assert "".join(p.text for p in parts) == diff
    assert all(0 < len(p.text) <= size for p in parts)
    assert {name for p in parts for name in p.files} == {"a.py", "b (1).py", "w.js"}
    assert (len(parts) == 1) is (size == 60_000)


@pytest.mark.parametrize("diff", ["", "только текст", file("a.py"), "обрывок\n" + file("a.py") + file("b.py")])
def test_truncated_change_is_refused(diff):
    with pytest.raises(role.Incomplete):
        role.begin(ITEM, pull(files=2), run(), diff)


def test_small_change_is_one_question():
    diff = file("a.py")
    memo, asked = read_all(role.begin(ITEM, pull(), run(), diff), diff, [answer()])
    assert asked == [{"goal": "Цель", "sha": SHA, "diff": diff, "ci": {"status": "success", "run": 29},
                      "pull": {"title": "", "text": "", "cut": False}}]
    approved, reason, evidence = role.verdict(memo)
    assert (approved, reason) == (True, "Проверено")
    assert evidence["model_served"] == CHOICE["model"] and evidence["ci"] == 29 and evidence["base"] == BASE


def test_the_model_knows_the_ci_result_and_what_the_author_says():
    token = "ghp_" + "a" * 36
    about = pull(title="Правила банка", body=f"Закрывает часть цели {token} " + "я" * role.ABOUT)
    diff = file("a.py")
    rules, facts = (m["content"] for m in role.request(role.begin(ITEM, about, run(), diff), diff, "Цель", "").messages)
    facts = json.loads(facts)
    assert facts["ci"] == {"status": "success", "run": run()["id"]} and "итог CI" in rules
    assert facts["pull"]["title"] == "Правила банка" and facts["pull"]["cut"] and token not in facts["pull"]["text"]
    assert len(facts["pull"]["text"]) == role.ABOUT


def test_large_change_is_read_whole_before_the_verdict():
    diff = file("big.py", 9000) + file("last.py")
    assert len(diff) > 2 * role.PART
    memo = role.begin(ITEM, pull(files=2), run(), diff)
    total = memo["parts"]
    replies = [answer(n != 1, f"вывод {n}") for n in range(total)]
    memo, asked = read_all(memo, diff, replies)
    assert total > 2 and "".join(a["diff"] for a in asked) == diff
    assert [a["part"] for a in asked] == list(range(1, total + 1)) and asked[-1]["files"] == ["big.py", "last.py"]
    assert asked[-1]["notes"] == [f"вывод {n}" for n in range(total - 1)]
    assert asked[1]["starts_inside_file"] and not asked[0]["starts_inside_file"]
    approved, reason, evidence = role.verdict(memo)
    assert approved is False and reason == f"Часть 2/{total}: вывод 1"
    assert evidence["coverage"]["parts"] == len(evidence["reviews"]) == total
    with pytest.raises(ValueError):
        role.accept(memo, answer())


def test_secret_is_masked_before_the_text_is_cut():
    secret = "".join(('-----BEG', 'IN PRIVA', 'TE KEY', '-----\n')) + "".join(f"+{'k' * 60}\n" for _ in range(300)) + "-----END PRIVATE KEY-----\n"
    head = file("a.py", 1)
    diff = head + "+x\n" * ((role.PART - len(head) - len(secret) // 2) // 3) + secret + file("b.py", 3000)
    assert any("kkk" in p.text and "PRIVATE" in p.text for p in role.split(diff, 2)[1:])  # the cut is inside the key
    memo, asked = role.begin(ITEM, pull(files=2), run(), diff), []
    memo, asked = read_all(memo, diff, [answer()] * memo["parts"])
    assert len(asked) > 1 and "kkkk" not in json.dumps(asked)


def test_binary_file_is_never_approved_by_the_model():
    diff = file("a.py") + "diff --git a/i.png b/i.png\nBinary files a/i.png and b/i.png differ\n"
    start = role.begin(ITEM, pull(files=2), run(), diff)
    approved, reason, _ = role.verdict(read_all(start, diff, [answer()])[0])
    assert approved is None and "i.png" in reason
    assert role.verdict(read_all(start, diff, [answer(False, "Ошибка")])[0])[:2] == (False, "Ошибка")


def test_request_refuses_another_text():
    memo = role.begin(ITEM, pull(), run(), file("a.py"))
    with pytest.raises(role.Incomplete):
        role.request(memo, file("a.py", 2), "Цель", "")


@pytest.mark.parametrize("reply", [
    Answer("не JSON", answer().job), Answer('{"approved":"true","reason":"x"}', answer().job),
    Answer('{"approved":true,"reason":" "}', answer().job), Answer('{"approved":true}', answer().job),
    answer(route={"queue": "agent.other", "version": 1, "chosen": CHOICE}), answer(route={}),
    answer(route={"queue": "agent.office.qa", "version": 1, "chosen": {**CHOICE, "provider": "groq"}}),
    answer(model_served=None), answer(model_served=" "),
])
def test_unconfirmed_answer_is_not_a_review(reply):
    memo = role.begin(ITEM, pull(), run(), file("a.py"))
    with pytest.raises((ValueError, KeyError)):
        role.accept(memo, reply)
    assert role.verdict(memo) is None


def test_verdict_belongs_to_the_current_sha_and_change():
    diff = file("a.py")
    memo = role.begin(ITEM, pull(), run(), diff)
    moved = pull(base={"ref": "master", "sha": TREE, "repo": REPO})
    assert role.still_current(memo, ITEM, moved, [run()], diff)[0] == "wait"
    fresh = run(pull_requests=[{"number": 7, "head": {"sha": SHA}, "base": {"sha": TREE}}])
    assert role.still_current(memo, ITEM, moved, [fresh], diff)[0] == "stale"
    assert role.still_current(memo, ITEM, pull(), [run()], file("a.py", 2))[0] == "again"
    assert role.still_current(memo, ITEM, pull(), [run(conclusion="failure")], diff)[0] == "wait"
    assert role.still_current(memo, ITEM, pull(head={"sha": BASE, "repo": REPO}), [run()], diff)[0] == "stale"
    other = {**ITEM, "sha": BASE}
    head = pull(head={"sha": BASE, "repo": REPO})
    assert role.still_current(memo, other, head, [run(head_sha=BASE)], diff)[0] == "stale"


@pytest.mark.asyncio
async def test_qa_writes_join_the_callers_transaction(sqlite_db):
    """The engine records the end of the event and the verdict together or not at all."""
    from dashboard.console.studio_team import state as st
    key = {"room": "main", "task_id": "code"}
    await tasks.open_task(**key, title="Fix", project="Vera", agent="dot", paths=None)
    await tasks.claim(**key, agent="dot", lease_seconds=900)
    async with sqlite_db() as db:
        await record_event(db, **key, kind="qa_required", data={"role": "developer"})
    rev = (await qa_submit.submit(**key, agent="dot", fencing_token=1, repo="muai", pr=7, sha=SHA))["revision"]
    memo, _ = read_all(role.begin(ITEM, pull(), run(), file("a.py")), file("a.py"), [answer()])
    approved, reason, evidence = role.verdict(memo)

    async def effect():
        async with st._use() as db:
            started, _, _ = await qa_take.start(**key, revision=rev, ci=29, base=BASE, tree=TREE, session=db)
            return await qa_verdict.finish(**key, revision=started, approved=approved, reason=reason,
                                           evidence=evidence, session=db)

    with pytest.raises(RuntimeError):
        async with st.atomic():
            await effect()
            raise RuntimeError
    assert (await qa_queue.instructions("main", [key]))["code"]["state"] == "qa_submitted"
    async with st.atomic():
        await effect()
    assert (await qa_queue.instructions("main", [key]))["code"]["state"] == "qa_passed"
    assert (await tasks.release(**key, agent="dot", fencing_token=1, status="done"))["status"] == "done"
