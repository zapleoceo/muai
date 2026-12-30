"""The server reviewer reads the whole diff of the exact revision or names why it cannot. Never a pass on doubt."""
import httpx
import pytest
from office_qa_legacy import legacy_review  # noqa: F401
from sqlalchemy import select
from vera_mcp import qa_tools, qa_worker
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room import qa_coverage, tasks
from vera_shared.room.qa import latest
from vera_shared.room.task_errors import StaleLease, TaskBusy

BASE = "b" * 40
HEAD = "a" * 40


def patch_of(*names, body="-return 0\n+return 1\n"):
    return "".join(f"diff --git a/{n} b/{n}\n--- a/{n}\n+++ b/{n}\n@@ -1 +1 @@\n{body}" for n in names)


def pull(repo, files, head=HEAD, base=BASE):
    side = {"full_name": f"zapleoceo/{repo}"}
    return {"state": "open", "draft": False, "changed_files": files,
            "base": {"ref": "master", "sha": base, "repo": side}, "head": {"sha": head, "repo": side}}


def item(repo, pr):
    return {"state": "qa_submitted", "task_id": f"{repo}-card", "repo": repo, "pr": pr, "sha": HEAD,
            "revision": 12, "job": None, "ci": None, "tree": None, "base": None}


def github(repo, pr, names, patch, *, pulls=None, listing=None, diff_status=200, log=None):
    """A fake GitHub. `pulls` gives successive PR answers, `listing` overrides the file list."""
    names = list(names)
    answers = list(pulls or [pull(repo, len(names))])

    def handle(request):
        path, query = request.url.path, request.url.params
        if log is not None:
            log.append((path, query.get("page")))
        if path == f"/repos/zapleoceo/{repo}/pulls/{pr}":
            return httpx.Response(200, json=answers.pop(0) if len(answers) > 1 else answers[0])
        if path == f"/repos/zapleoceo/{repo}/pulls/{pr}/files":
            assert query["per_page"] == "100"
            rows = listing if listing is not None else [{"filename": n} for n in names]
            page = int(query["page"])
            return httpx.Response(200, json=rows[(page - 1) * 100:page * 100])
        assert path == f"/repos/zapleoceo/{repo}/compare/{BASE}...{HEAD}"
        assert request.headers["accept"] == "application/vnd.github.diff"
        return httpx.Response(diff_status, text=patch)
    return httpx.MockTransport(handle)


async def read(transport, card):
    receipt = {}
    async with qa_worker.ci_github.client(transport) as client:
        base, text = await qa_worker.review_diff(client, card, receipt)
    return base, text, receipt


# ── two projects, exact SHA and base ───────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("repo,pr", [("muai", 566), ("AIbroker", 330)])
async def test_both_projects_read_exact_sha_and_base(repo, pr):
    patch = patch_of("a.py", "b.py")
    base, text, receipt = await read(github(repo, pr, ["a.py", "b.py"], patch), item(repo, pr))
    assert (base, text) == (BASE, patch)
    assert receipt == {"files": 2, "chars": len(patch), "digest": qa_coverage.digest(patch),
                       "sha": HEAD, "base": BASE}


@pytest.mark.asyncio
async def test_file_list_is_read_page_by_page():
    names = [f"f{n}.py" for n in range(230)]
    log = []
    await read(github("muai", 566, names, patch_of(*names), log=log), item("muai", 566))
    pages = [page for path, page in log if path.endswith("/files")]
    assert pages == ["1", "2", "3"]


# ── long patch: complete, but longer than one server review ────────────


@pytest.mark.asyncio
async def test_long_patch_is_named_as_too_long_not_as_github_failure():
    patch = patch_of("big.py", body="+x\n" * 25_000)
    with pytest.raises(qa_worker.ReviewSourceMismatch) as exc:
        await read(github("AIbroker", 330, ["big.py"], patch), item("AIbroker", 330))
    assert exc.value.cause == "too_long"
    assert "GitHub не вернул" not in str(exc.value) and "не замечание к коду" in str(exc.value)


@pytest.mark.asyncio
async def test_stream_over_four_limits_stops_reading():
    patch = patch_of("huge.py", body="+x\n" * 90_000)
    with pytest.raises(qa_worker.ReviewSourceMismatch) as exc:
        await read(github("muai", 566, ["huge.py"], patch), item("muai", 566))
    assert exc.value.cause == "too_long"


# ── partial answers fail closed ────────────────────────────────────────


@pytest.mark.asyncio
async def test_diff_with_fewer_files_than_the_pr_is_partial():
    with pytest.raises(qa_worker.ReviewSourceMismatch) as exc:
        await read(github("muai", 566, ["a.py", "b.py"], patch_of("a.py")), item("muai", 566))
    assert exc.value.cause == "partial_diff"


@pytest.mark.asyncio
async def test_short_file_list_is_partial():
    transport = github("muai", 566, ["a.py", "b.py"], patch_of("a.py", "b.py"), listing=[{"filename": "a.py"}])
    with pytest.raises(qa_worker.ReviewSourceMismatch) as exc:
        await read(transport, item("muai", 566))
    assert exc.value.cause == "partial_listing"


@pytest.mark.asyncio
async def test_diff_of_other_files_does_not_count():
    transport = github("muai", 566, ["a.py", "b.py"], patch_of("a.py", "c.py"))
    with pytest.raises(qa_worker.ReviewSourceMismatch) as exc:
        await read(transport, item("muai", 566))
    assert exc.value.cause == "diff_files_mismatch"


@pytest.mark.asyncio
async def test_github_refusing_a_large_diff_is_named():
    transport = github("muai", 566, ["a.py"], "", diff_status=406)
    with pytest.raises(qa_worker.ReviewSourceMismatch) as exc:
        await read(transport, item("muai", 566))
    assert exc.value.cause == "github_refused"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 429, 500])
async def test_limit_or_outage_waits_and_rejects_nothing(status):
    transport = github("muai", 566, ["a.py"], "", diff_status=status)
    with pytest.raises(httpx.HTTPStatusError):
        await read(transport, item("muai", 566))


def test_binary_and_empty_and_cap_are_separate_causes():
    binary = "diff --git a/i.png b/i.png\nBinary files a/i.png and b/i.png differ\n"
    with pytest.raises(qa_coverage.Incomplete) as exc:
        qa_coverage.coverage(binary, ["i.png"], 1)
    assert exc.value.cause == "binary"
    with pytest.raises(qa_coverage.Incomplete) as exc:
        qa_coverage.coverage(" \n", [], 0)
    assert exc.value.cause == "empty"
    full = [[{"filename": f"{p}-{n}"} for n in range(100)] for p in range(30)]
    with pytest.raises(qa_coverage.Incomplete) as exc:
        qa_coverage.listed(full, 3000)
    assert exc.value.cause == "listing_cap"


# ── mismatched SHA ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_other_head_sha_is_stale_before_any_diff_read():
    log = []
    transport = github("AIbroker", 330, ["a.py"], patch_of("a.py"), pulls=[pull("AIbroker", 1, head="c" * 40)], log=log)
    with pytest.raises(qa_worker.ReviewSourceMismatch):
        await read(transport, item("AIbroker", 330))
    assert [path for path, _ in log] == ["/repos/zapleoceo/AIbroker/pulls/330"]


@pytest.mark.asyncio
async def test_head_moving_during_the_read_discards_the_diff():
    moved = [pull("muai", 1), pull("muai", 1, head="c" * 40)]
    with pytest.raises(qa_worker.ReviewSourceMismatch):
        await read(github("muai", 566, ["a.py"], patch_of("a.py"), pulls=moved), item("muai", 566))


@pytest.mark.asyncio
async def test_base_moving_during_the_read_retries_without_rejecting(monkeypatch):
    moved = [pull("muai", 1), pull("muai", 1, base="d" * 40)]
    rejected = []

    async def pending(*args, **kwargs):
        return [item("muai", 566)]

    async def reject(*args):
        rejected.append(args)

    monkeypatch.setattr(qa_worker.qa_queue, "pending", pending)
    monkeypatch.setattr(qa_worker.qa_switch, "engine_takes", lambda *args: False)
    monkeypatch.setattr(qa_worker.qa_verdict, "reject_source", reject)
    client = qa_worker.ci_github.client
    transport = github("muai", 566, ["a.py"], patch_of("a.py"), pulls=moved)
    monkeypatch.setattr(qa_worker.ci_github, "client", lambda: client(transport))
    assert await qa_worker.review_pass() == 45
    assert rejected == []


# ── pause and refusal of the card are not bypassed ─────────────────────


@pytest.mark.asyncio
async def test_paused_card_is_neither_rejected_nor_reviewed(monkeypatch):
    started = []

    async def pending(*args, **kwargs):
        return [item("muai", 566)]

    async def paused(*args):
        raise TaskBusy("ОТК приостановлен")

    async def check(*args, **kwargs):
        started.append(args)

    monkeypatch.setattr(qa_worker.qa_queue, "pending", pending)
    monkeypatch.setattr(qa_worker.qa_switch, "engine_takes", lambda *args: False)
    monkeypatch.setattr(qa_worker.qa_verdict, "reject_source", paused)
    monkeypatch.setattr(qa_worker.qa_broker, "check", check)
    client = qa_worker.ci_github.client
    transport = github("muai", 566, ["a.py"], patch_of("a.py", "b.py"))
    monkeypatch.setattr(qa_worker.ci_github, "client", lambda: client(transport))
    assert await qa_worker.review_pass() == 15
    assert started == []


@pytest.mark.asyncio
async def test_cards_of_one_batch_pr_share_one_read_and_get_own_reviews(monkeypatch):
    cards = [{**item("muai", 599), "task_id": f"card-{n}", "revision": 20 + n} for n in range(3)]
    log, started = [], []

    async def pending(*args, **kwargs):
        return cards

    async def check(room, task_id, revision, ci, base, tree, diff, *, verify):
        started.append((task_id, revision, base, diff))
        return {"status": "qa_running"}

    monkeypatch.setattr(qa_worker.qa_queue, "pending", pending)
    monkeypatch.setattr(qa_worker.qa_switch, "engine_takes", lambda *args: False)
    monkeypatch.setattr(qa_worker.qa_broker, "check", check)
    client = qa_worker.ci_github.client
    patch = patch_of("a.py")
    transport = github("muai", 599, ["a.py"], patch, log=log)
    monkeypatch.setattr(qa_worker.ci_github, "client", lambda: client(transport))
    assert await qa_worker.review_pass() == 5
    assert sum(path.endswith(f"compare/{BASE}...{HEAD}") for path, _ in log) == 1
    assert started == [(f"card-{n}", 20 + n, BASE, patch) for n in range(3)]


# ── a hand-in the reviewer would refuse unread is refused at once ─────


def _at_github(monkeypatch, answer):
    client = qa_worker.ci_github.client
    monkeypatch.setattr(qa_worker.ci_github, "client", lambda: client(httpx.MockTransport(answer)))


@pytest.mark.asyncio
@pytest.mark.parametrize(("change", "found"), [
    ({}, (HEAD, False)),
    ({"draft": True}, (HEAD, True)),
    ({"head": {"sha": "c" * 40}}, ("c" * 40, False)),
], ids=["ready", "draft", "old_sha"])
async def test_the_last_sha_and_the_draft_are_read_at_the_hand_in(monkeypatch, change, found):
    _at_github(monkeypatch, lambda _request: httpx.Response(200, json={**pull("muai", 1), **change}))
    assert await qa_worker.last_sha("muai", 12, HEAD) == found


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [httpx.Response(403), httpx.Response(502), httpx.Response(200, json={})])
async def test_github_that_does_not_answer_never_stops_a_hand_in(monkeypatch, answer):
    _at_github(monkeypatch, lambda _request: answer)
    assert await qa_worker.last_sha("muai", 12, HEAD) == (HEAD, False)


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "error", "match", "read"), [
    ("moved", None, None, True),
    ("draft", None, None, True),
    ("wrong_fence", StaleLease, "no lease", False),
    ("wrong_repo", ValueError, "не соответствует", False),
    ("lost_lease", StaleLease, "no lease", True),
])
async def test_a_hand_in_takes_the_last_sha_and_only_from_the_holder(sqlite_db, monkeypatch, case, error, match, read):
    key = {"room": "main", "task_id": "t1"}
    holder = {**key, "agent": "dot"}
    await tasks.open_task(**holder, title="Fix", project="Vera", paths=None)
    fencing = (await tasks.claim(**holder, lease_seconds=900))["fencing_token"]
    reads = []

    async def read_pr(repo, pr, sha):
        reads.append((repo, pr, sha))
        if case == "lost_lease":
            await tasks.release(**holder, fencing_token=fencing, status="open")
            await tasks.claim(**{**key, "agent": "another"}, lease_seconds=900)
        return ("c" * 40 if case == "moved" else sha), case == "draft"

    monkeypatch.setattr(qa_tools, "last_sha", read_pr)
    monkeypatch.setattr(qa_tools, "client_of", lambda _ctx: "dot")
    hand_in = qa_tools.room_task_qa_submit("t1", fencing + (case == "wrong_fence"),
                                           "AIbroker" if case == "wrong_repo" else "muai", 12, HEAD, None)
    if error:
        with pytest.raises(error, match=match):
            await hand_in
    else:
        result = await hand_in
        assert result["status"] == "qa_not_required" and ("draft" in result) == (case == "draft")
        assert result.get("sha") == ("c" * 40 if case == "moved" else None)
    assert reads == ([("muai", 12, HEAD)] if read else [])
    async with sqlite_db() as db:
        assert await latest(db, await db.get(RoomTaskRow, ("main", "t1"))) is None  # проверку сдача не создаёт
        event = await db.scalar(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "metadata_updated"))
        assert (event and event.data["sha"]) == {"moved": "c" * 40, "draft": HEAD}.get(case)
