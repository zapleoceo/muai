"""Production ships a merged pull request that passed the full CI on its own head."""
from __future__ import annotations

import json
import os
import re
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

VERA = Path(__file__).resolve().parents[2]
SCRIPT = VERA / "scripts" / "ci_reuse_tests.py"
module = runpy.run_path(str(SCRIPT))
merged_head, passed_ci = module["merged_head"], module["passed_ci"]
REPO, SHA = "owner/repo", "a" * 40
PR = 13
GATE = [{"name": name, "conclusion": "success", "run_attempt": 1, "head_sha": SHA}
        for name in module["GATE_JOBS"]]


@pytest.mark.skipif(not shutil.which("bash") or not shutil.which("jq"), reason="bash and jq required")
@pytest.mark.parametrize(("status", "conclusion", "sha", "test_passed", "receipt", "attempt", "expected"), [
    ("completed", "success", SHA, "true", SHA, "1", "reused_full=12"),
    ("queued", None, SHA, "true", SHA, "1", "run_checks=true"),
    ("completed", "cancelled", SHA, "true", SHA, "1", "run_checks=true"),
    ("completed", "success", "b" * 40, "true", SHA, "1", "run_checks=true"),
    ("completed", "success", SHA, "false", SHA, "1", "run_checks=true"),
    ("completed", "success", SHA, "true", "", "1", "run_checks=true"),
    ("completed", "success", SHA, "true", SHA, "2", "run_checks=true"),
])
def test_automatic_background_reuses_only_an_actual_green_full_run(
    tmp_path, status, conclusion, sha, test_passed, receipt, attempt, expected,
):
    workflow = yaml.safe_load((VERA.parent / ".github/workflows/deploy.yml").read_text(encoding="utf-8"))
    scope = next(step for step in workflow["jobs"]["docs"]["steps"] if step.get("id") == "scope")
    reuse, _, _ = scope["run"].partition('if [ "$CI_MANUAL" = true ]; then')
    runs = {"workflow_runs": [{"id": 12, "path": ".github/workflows/deploy.yml", "head_sha": sha,
                               "event": "workflow_dispatch", "display_title": "Full tests of master",
                               "status": status, "conclusion": conclusion}]}
    output = tmp_path / "output"
    summary = tmp_path / "summary"
    env = {**os.environ, "CI_BACKGROUND": "true", "CI_BACKGROUND_BROWSER_SCOPE": "true",
           "CI_HEAD": SHA, "CI_RECEIPT_SHA": receipt, "GITHUB_REPOSITORY": REPO, "GITHUB_RUN_ATTEMPT": attempt,
           "GITHUB_OUTPUT": output.as_posix(), "GITHUB_STEP_SUMMARY": summary.as_posix(),
           "TEST_RUNS": json.dumps(runs), "TEST_PASSED": test_passed}
    gh = '''gh() {
        case "$2" in
          */12/jobs*) printf '%s\\n' "$TEST_PASSED" ;;
          */actions/runs*) printf '%s\\n' "$TEST_RUNS" ;;
          *) return 1 ;;
        esac
    }\n'''
    subprocess.run(["bash", "-e", "-o", "pipefail", "-c",
                    gh + reuse + 'echo "run_checks=true" >> "$GITHUB_OUTPUT"'], env=env, check=True)
    assert output.read_text().strip() == expected


@pytest.fixture
def repo(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    def commit(name, text="x"):
        (tmp_path / name).write_text(text)
        git("add", ".")
        git("commit", "-qm", name)
        return git("rev-parse", "HEAD")

    git("init", "-q", "-b", "master")
    git("config", "user.name", "CI test")
    git("config", "user.email", "ci@example.invalid")
    git("config", "commit.gpgsign", "false")
    monkeypatch.chdir(tmp_path)
    before = commit("base")
    git("checkout", "-qb", "release/1")
    topic = commit("feature")
    git("checkout", "-q", "master")
    return git, commit, before, topic


def test_merge_names_the_pull_request_commit_even_if_master_moved(repo):
    git, commit, before, topic = repo
    git("merge", "-q", "--no-ff", "-m", "first", topic)
    assert merged_head(git("rev-parse", "HEAD"), before) == topic
    git("reset", "-q", "--hard", before)
    moved = commit("other")
    git("merge", "-q", "--no-ff", "-m", "second", topic)
    assert merged_head(git("rev-parse", "HEAD"), moved) == topic


def test_a_push_that_is_not_one_merge_names_nothing(repo):
    git, commit, before, topic = repo
    assert merged_head(commit("direct"), before) is None
    git("merge", "-q", "--no-ff", "-m", "after a direct commit", topic)
    assert merged_head(git("rev-parse", "HEAD"), before) is None


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")
def test_rerun_checkout_receipt_reads_both_parents_from_a_shallow_clone(repo, tmp_path_factory):
    git, _, base, topic = repo
    git("merge", "-q", "--no-ff", "-m", "release", topic)
    merge, tree = git("rev-parse", "HEAD", "HEAD^{tree}").splitlines()
    checkout = tmp_path_factory.mktemp("rerun") / "checkout"
    git("clone", "-q", "--depth=1", Path.cwd().as_uri(), str(checkout))
    assert git("-C", str(checkout), "rev-parse", "--is-shallow-repository") == "true"

    action = VERA.parent / ".github/actions/qa-checkout-proof/action.yml"
    script = yaml.safe_load(action.read_text(encoding="utf-8"))["runs"]["steps"][0]["run"]
    subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
        cwd=checkout, check=True,
        env=dict(os.environ, GITHUB_RUN_ATTEMPT="2", QA_JOB_NAME="test-shard (1)",
                 RUNNER_TEMP=checkout.as_posix(), GITHUB_OUTPUT=(checkout / "output").as_posix()),
    )
    assert (checkout / "qa-job-checkout").read_text().split() == [merge, base, topic, tree]
    assert (checkout / "output").read_text().startswith(f"name=qa-checkout-v2-2-{merge}-{base}-{topic}-{tree}-")


def api(run=None, jobs=None, missing=0, *, receipt_pr=PR, current=None):
    entry = {"id": 7, "event": "pull_request", "conclusion": "success", "head_sha": SHA, "run_attempt": 1,
             "path": ".github/workflows/deploy.yml", "status": "completed",
             "head_repository": {"full_name": REPO}} | (run or {})
    listed = GATE if jobs is None else jobs

    def fetch(path):
        if path.endswith("/runs/7/jobs?per_page=100"):
            return {"total_count": len(listed) + missing, "jobs": listed}
        if path.endswith("/runs/7/artifacts?per_page=100"):
            receipt = {"name": f"qa-source-pr-1-{receipt_pr}-{SHA}", "expired": False}
            return {"total_count": 1, "artifacts": [receipt]}
        if path.endswith("/runs/7"):
            return entry | (current or {})
        assert f"head_sha={SHA}&" in path
        return {"total_count": 1, "workflow_runs": [entry]}
    return fetch


def test_waits_for_the_newest_matching_run_without_falling_back(monkeypatch):
    clock, polls = [0], []
    older = {"id": 6, "conclusion": "success"}
    latest = {"id": 7, "conclusion": None, "status": "in_progress"}
    globals_ = passed_ci.__globals__
    monkeypatch.setitem(globals_, "monotonic", lambda: clock[0])
    monkeypatch.setitem(globals_, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))

    def fetch(path):
        if "/runs/7" in path:
            return api()(path)
        polls.append(clock[0])
        if clock[0] >= 15:
            latest.update(conclusion="success", status="completed")
        prior = api(older)(path)["workflow_runs"][0]
        current = api(latest)(path)["workflow_runs"][0]
        return {"total_count": 2, "workflow_runs": [prior, current]}

    assert not passed_ci(REPO, SHA, fetch, pr=PR, wait_seconds=10)
    assert polls == [0, 10]
    assert passed_ci(REPO, SHA, fetch, pr=PR, wait_seconds=20)


def test_green_quick_run_of_the_head_is_enough():
    quick = [{"name": "test", "conclusion": "skipped"}, {"name": "test-shard", "conclusion": "skipped"}]
    assert passed_ci(REPO, SHA, api(), pr=PR)
    assert passed_ci(REPO, SHA, api(jobs=[*GATE, *quick]), pr=PR)
    assert passed_ci(REPO, SHA, api(run={"pull_requests": [{"number": PR, "base": {"ref": "master"}}]}), pr=PR)


def test_another_pull_request_or_a_new_attempt_is_not_a_proof():
    assert not passed_ci(REPO, SHA, api(receipt_pr=PR + 1), pr=PR)
    assert not passed_ci(REPO, SHA, api(run={"pull_requests": [
        {"number": PR + 1, "base": {"ref": "master"}}, {"number": PR, "base": {"ref": "staging"}},
    ]}), pr=PR)
    restarted = api(current={"run_attempt": 2, "status": "in_progress", "conclusion": None})
    assert not passed_ci(REPO, SHA, restarted, pr=PR)
    assert passed_ci(REPO, SHA, api(run={"run_attempt": 2}), pr=PR)


def test_rerun_of_failed_jobs_keeps_the_receipt_of_the_first_attempt():
    """GitHub lists the untouched docs job under attempt 2, its receipt still says attempt 1."""
    jobs = [{**job, "run_attempt": 2} for job in GATE]
    assert passed_ci(REPO, SHA, api(run={"run_attempt": 2}, jobs=jobs), pr=PR)
    assert not passed_ci(REPO, SHA, api(run={"run_attempt": 2}, jobs=jobs, receipt_pr=PR + 1), pr=PR)


def test_a_rerun_started_mid_check_uses_the_remaining_wait(monkeypatch):
    clock = [0]
    globals_ = passed_ci.__globals__
    monkeypatch.setitem(globals_, "monotonic", lambda: clock[0])
    monkeypatch.setitem(globals_, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))

    def fetch(path):
        if clock[0] == 0:
            return api(current={"run_attempt": 2, "status": "in_progress", "conclusion": None})(path)
        return api(run={"run_attempt": 2})(path)

    assert passed_ci(REPO, SHA, fetch, pr=PR, wait_seconds=20)
    assert clock[0] == 15


CANCELLED = {"id": 6, "conclusion": "cancelled"}


@pytest.mark.parametrize("early", ["cut short", "no run", "only the cancelled run", "no receipt", "no jobs"])
def test_an_incomplete_answer_right_after_the_merge_is_read_again(monkeypatch, early):
    clock = [0]
    globals_ = passed_ci.__globals__
    monkeypatch.setitem(globals_, "monotonic", lambda: clock[0])
    monkeypatch.setitem(globals_, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))

    def fetch(path):
        answer = api()(path.replace("/runs/6/", "/runs/7/"))
        if clock[0]:
            return answer
        if "head_sha=" in path:
            runs = answer["workflow_runs"]
            return {"cut short": {"total_count": 2, "workflow_runs": runs},
                    "no run": {"total_count": 0, "workflow_runs": []},
                    "only the cancelled run": {"total_count": 1, "workflow_runs": [runs[0] | CANCELLED]},
                    }.get(early, answer)
        if "/artifacts" in path and early == "no receipt":
            return {"total_count": 0, "artifacts": []}
        if "/jobs" in path and early == "no jobs":
            return {"total_count": 0, "jobs": []}
        return answer

    assert passed_ci(REPO, SHA, fetch, pr=PR, wait_seconds=360)
    assert clock[0] == 15


@pytest.mark.parametrize("conclusion", ["failure", "timed_out", "startup_failure", "action_required"])
def test_a_red_run_stops_at_once_and_says_why(monkeypatch, capsys, conclusion):
    monkeypatch.setitem(passed_ci.__globals__, "sleep", lambda _: pytest.fail("A red run is final"))
    assert not passed_ci(REPO, SHA, api({"conclusion": conclusion}), pr=PR, wait_seconds=360)
    assert f"run 7 is {conclusion}" in capsys.readouterr().err


def test_a_newer_run_with_a_different_source_receipt_does_not_mask_the_pr():
    def fetch(path):
        if path.endswith("/runs/8/artifacts?per_page=100"):
            return {"artifacts": [{"name": f"qa-source-pr-1-{PR + 1}-{SHA}", "expired": False}]}
        if "head_sha=" in path:
            matching = api()(path)["workflow_runs"][0]
            foreign = matching | {"id": 8, "conclusion": "failure"}
            return {"total_count": 2, "workflow_runs": [matching, foreign]}
        return api()(path)

    assert passed_ci(REPO, SHA, fetch, pr=PR)


def test_merged_pr_can_appear_after_the_first_association_read(monkeypatch):
    clock = [0]
    source_number = module["_source_number"]
    globals_ = source_number.__globals__
    matches = [{"number": PR, "merge_commit_sha": SHA, "head": {"sha": SHA}, "base": {"ref": "master"}}]
    monkeypatch.setitem(globals_, "monotonic", lambda: clock[0])
    monkeypatch.setitem(globals_, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setitem(globals_, "_fetch", lambda _: matches if clock[0] else [])

    assert source_number(REPO, SHA, SHA, 20) == PR
    assert clock[0] == 15


@pytest.mark.parametrize("run", [
    {"conclusion": "failure"}, {"conclusion": None}, {"event": "push"}, {"head_sha": "b" * 40},
    {"path": ".github/workflows/other.yml"}, {"head_repository": {"full_name": "fork/repo"}}, {"head_repository": None},
])
def test_any_other_run_is_not_a_proof(run):
    assert not passed_ci(REPO, SHA, api(run), pr=PR)


@pytest.mark.parametrize("name", module["GATE_JOBS"])
def test_a_missing_gate_job_is_not_a_proof(name):
    without = [job for job in GATE if job["name"] != name]
    for jobs in (without, [*without, {"name": name, "conclusion": "skipped"}], [*GATE, GATE[0]]):
        assert not passed_ci(REPO, SHA, api(jobs=jobs), pr=PR)
    assert not passed_ci(REPO, SHA, api(missing=1), pr=PR)


@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_cli_answers_false_when_it_cannot_ask_github(repo, event):
    git, _, before, topic = repo
    git("merge", "-q", "--no-ff", "-m", "release", topic)
    env = dict(os.environ, CI_EVENT=event, CI_HEAD=git("rev-parse", "HEAD"), CI_BEFORE=before)
    env.pop("GITHUB_REPOSITORY", None)
    answer = subprocess.check_output([sys.executable, str(SCRIPT)], env=env, text=True)
    assert answer.strip() == "false"


def test_cli_ships_two_pull_requests_merged_one_after_another(repo, monkeypatch, capsys):
    git, commit, before, first = repo
    git("checkout", "-qb", "second", before)
    second = commit("second")
    git("checkout", "-q", "master")
    main = module["main"]
    monkeypatch.setitem(main.__globals__, "passed_ci", lambda _, head, __, **kw: head in (first, second))
    monkeypatch.setitem(main.__globals__, "_fetch", lambda _: [{
        "number": PR, "merge_commit_sha": os.environ["CI_HEAD"],
        "head": {"sha": git("rev-parse", "HEAD^2")}, "base": {"ref": "master"},
    }])
    monkeypatch.setenv("CI_EVENT", "push")
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    for topic in (first, second):
        monkeypatch.setenv("CI_BEFORE", git("rev-parse", "HEAD"))
        git("merge", "-q", "--no-ff", "-m", "release", topic)
        monkeypatch.setenv("CI_HEAD", git("rev-parse", "HEAD"))
        main()
        assert capsys.readouterr().out == "true\n"


def _production_run(run_id, sha, **overrides):
    return {"id": run_id, "head_sha": sha, "head_branch": "master", "event": "push", "conclusion": "success",
            "head_repository": {"full_name": REPO}, "path": ".github/workflows/deploy.yml",
            "updated_at": "2026-12-24T11:05:00Z"} | overrides


def _deploy_job(sha, **overrides):
    return {"name": "deploy", "head_sha": sha, "conclusion": "success",
            "completed_at": "2026-12-24T11:00:00Z"} | overrides


def _production_api(runs, jobs, *, missing_jobs=0):
    def fetch(path):
        if path == f"/repos/{REPO}/actions/workflows/deploy.yml/runs?branch=master&status=success&per_page=50":
            return {"total_count": len(runs) + 51, "workflow_runs": runs}
        for run_id, listed in jobs.items():
            if path == f"/repos/{REPO}/actions/runs/{run_id}/jobs?per_page=100":
                return {"total_count": len(listed) + missing_jobs, "jobs": listed}
        pytest.fail(f"Unexpected API request: {path}")
    return fetch


def test_recovery_base_checks_ancestry_and_uses_deploy_completion(repo):
    _, commit, base, unrelated = repo
    intermediate = commit("intermediate")
    head = commit("next")
    runs = [
        _production_run(1, base, event="workflow_dispatch"),
        _production_run(2, intermediate, updated_at="2026-12-24T14:00:00Z"),
        _production_run(3, unrelated, updated_at="2026-12-24T15:00:00Z"),
        _production_run(4, head, updated_at="2026-12-24T16:00:00Z"),
    ]
    jobs = {
        1: [_deploy_job(base)],
        2: [_deploy_job(intermediate, completed_at="2026-12-24T10:30:00Z")],
        4: [_deploy_job(head, conclusion="skipped")],
    }
    assert module["_recovery_base"](REPO, head, _production_api(runs, jobs)) == base


@pytest.mark.parametrize("overrides", [
    {"head_branch": "release/example"},
    {"event": "pull_request"},
    {"path": ".github/workflows/other.yml"},
    {"head_repository": {"full_name": "fork/repo"}},
    {"conclusion": "failure"},
    {"head_sha": "master~1"},
])
def test_recovery_base_requires_a_production_run(repo, overrides):
    _, commit, base, _ = repo
    run = _production_run(1, base) | overrides
    assert module["_recovery_base"](REPO, commit("next"), _production_api([run], {})) is None


@pytest.mark.parametrize(("overrides", "copies", "missing"), [
    ({}, 1, 1), ({}, 2, 0), ({}, 0, 0), ({"conclusion": "cancelled"}, 1, 0),
    ({"head_sha": SHA}, 1, 0), ({"completed_at": None}, 1, 0),
])
def test_recovery_base_requires_one_confirmed_deploy_job(repo, overrides, copies, missing):
    _, commit, base, _ = repo
    fetch = _production_api([_production_run(1, base)], {1: [_deploy_job(base) | overrides] * copies},
                            missing_jobs=missing)
    assert module["_recovery_base"](REPO, commit("next"), fetch) is None


def test_recovery_base_rejects_invalid_head_before_querying_history():
    assert module["_recovery_base"](REPO, "master~1", None) is None


@pytest.mark.parametrize("confirmed", [True, False])
def test_recovery_base_cli_only_prints_a_confirmed_sha(repo, monkeypatch, capsys, confirmed):
    _, commit, base, _ = repo
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("CI_HEAD", commit("next"))
    command = module["_print_recovery_base"]
    jobs = [_deploy_job(base)] if confirmed else []
    monkeypatch.setitem(command.__globals__, "_fetch", _production_api([_production_run(1, base)], {1: jobs}))
    assert command() == (0 if confirmed else 1)
    captured = capsys.readouterr()
    assert captured.out == (f"{base}\n" if confirmed else "")
    assert bool(captured.err) is not confirmed


def test_browser_base_covers_coalesced_merges_and_rejects_partial_proof(repo):
    _, commit, base, unrelated = repo
    ui = commit("ui.js")
    head = commit("server.py")

    def run(identifier, sha):
        return {"id": identifier, "head_sha": sha, "path": module["WORKFLOW"],
                "event": "workflow_dispatch", "conclusion": "success", "head_branch": "master",
                "head_repository": {"full_name": REPO}}

    def fetch(path):
        if "workflows/deploy.yml/" in path:
            return {"workflow_runs": [run(3, unrelated), run(2, ui), run(1, base)]}
        if "workflows/browser-nightly.yml/" in path:
            return {"workflow_runs": []}
        identifier = int(path.split("/runs/")[1].split("/")[0])
        sha, count = {1: (base, 8), 2: (ui, 4)}[identifier]
        jobs = [{"name": f"console-e2e ({i})", "head_sha": sha, "conclusion": "success"}
                for i in range(1, count + 1)]
        return {"jobs": jobs, "total_count": len(jobs)}

    assert module["_browser_base"](REPO, head, fetch) == base


@pytest.mark.skipif(not shutil.which("bash"), reason="bash required")
@pytest.mark.parametrize(("source_change", "change", "test_passed", "dispatch"), [
    ({}, {}, "true", False),
    ({}, {}, "false", True),
    ({}, {"status": "queued", "conclusion": None}, "false", False),
    ({}, {"status": "in_progress", "conclusion": None}, "false", False),
    ({}, {"conclusion": "cancelled"}, "true", True),
    ({}, {"conclusion": "failure"}, "true", True),
    ({}, {"conclusion": "skipped"}, "true", True),
    ({}, {"head_sha": "b" * 40}, "true", True),
    ({}, {"head_branch": "topic"}, "true", True),
    ({}, {"display_title": "Superseded background dispatch"}, "true", True),
    ({"head_sha": "b" * 40}, {}, "false", False),
    ({"run_attempt": 1}, {}, "false", False),
    ({"run_id": 230}, {}, "false", False),
    ({"conclusion": "skipped"}, {}, "false", False),
    ({"steps": [{"name": "Trigger restricted deploy", "conclusion": "skipped"}]}, {}, "false", False),
])
def test_background_dispatch_checks_source_and_reuses_only_same_full_run(source_change, change, test_passed, dispatch):
    workflow = yaml.safe_load(
        (VERA.parent / ".github/workflows/start-full-tests.yml").read_text(encoding="utf-8"))
    step = next(step for step in workflow["jobs"]["full-tests"]["steps"] if step.get("id") == "full")
    row = {"id": 123, "head_sha": SHA, "head_branch": "master", "display_title": "Full tests of master",
           "status": "completed", "conclusion": "success"}
    deployed = "c" * 40   # Master can already include later documentation merges.
    source = _deploy_job(deployed, run_id=231, run_attempt=2, status="completed",
                         steps=[{"name": "Trigger restricted deploy", "conclusion": "success"}])
    env = {**os.environ, "GITHUB_REPOSITORY": REPO, "TEST_HEAD": SHA, "TEST_PASSED": test_passed,
           "SOURCE_RUN": "231", "SOURCE_ATTEMPT": "2", "SOURCE_SHA": deployed,
           "TEST_SOURCE_JOBS": json.dumps({"jobs": [source | source_change]}),
           "TEST_PYTHON": Path(sys.executable).as_posix(), "TEST_RUNS": json.dumps({"workflow_runs": [row | change]})}
    mocks = '''python3() { "$TEST_PYTHON" "$@"; }
gh() {
    if [ "$1 $2" = "workflow run" ]; then echo dispatched; return; fi
    case "$2" in
      */runs/231/attempts/2/jobs"?per_page=100") printf '%s\n' "$TEST_SOURCE_JOBS" ;;
      */commits/master) printf '%s\n' "$TEST_HEAD" ;;
      */123/jobs*) printf '%s\n' "$TEST_PASSED" ;;
      *"event=workflow_dispatch&head_sha=$TEST_HEAD"*) printf '%s\n' "$TEST_RUNS" ;;
      *) return 1 ;;
    esac
}
'''
    response = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", mocks + step["run"]], env=env,
        capture_output=True, text=True, check=True)
    assert ("dispatched" in response.stdout.splitlines()) is dispatch
    assert "event=workflow_dispatch&head_sha=$head" in step["run"]
    assert step["run"].index("exit 0") < step["run"].index("gh workflow run")


def test_dispatch_has_its_own_trusted_workflow_and_queue():
    directory = VERA.parent / ".github/workflows"
    source = yaml.safe_load((directory / "deploy.yml").read_text(encoding="utf-8"))
    dispatch = yaml.safe_load((directory / "start-full-tests.yml").read_text(encoding="utf-8"))
    assert dispatch[True] == {"workflow_run": {"workflows": [source["name"]], "types": ["completed"], "branches": ["master"]}}
    assert "deploy-production" in source["concurrency"]["group"] and "full-tests" not in source["jobs"]
    assert dispatch["concurrency"] == {"group": "dispatch-vera-full-master", "cancel-in-progress": False}
    job = dispatch["jobs"]["full-tests"]
    for needed in ("workflow_run.event == 'push'", "workflow_run.conclusion == 'success'",
                   "workflow_run.path == '.github/workflows/deploy.yml'", "workflow_run.head_repository.full_name == github.repository"):
        assert needed in job["if"]
    assert job["permissions"] == {"actions": "write", "contents": "read"}
    assert len(job["steps"]) == 1 and "background=true" in job["steps"][0]["run"]


def test_deploy_needs_the_proof_or_every_green_test():
    workflow = yaml.safe_load(
        (VERA.parent / ".github/workflows/deploy.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    assert jobs["test-shard"]["if"] == "needs.docs.outputs.full == 'true'"
    assert "needs.test-shard.result == 'success'" in jobs["test"]["if"]
    assert "inputs.receipt_sha == github.sha" in jobs["docs"]["if"]
    # Пустая строка вместо true/false бракует весь файл, а снятый на ходу полный прогон не дошёл бы до конца никогда.
    assert workflow["concurrency"]["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    assert "inputs.receipt_sha != github.sha" in workflow["concurrency"]["group"]
    for job, places in (("test-shard", 3), ("console-e2e", 4)):
        assert f"inputs.background && {places} ||" in jobs[job]["strategy"]["max-parallel"]
    assert jobs["deploy"]["permissions"] == {"packages": "read"}  # this token is sent to the server
    assert "inputs.background != true" in jobs["deploy"]["if"]
    condition = jobs["deploy"]["if"]
    for needed in ("needs.docs.result == 'success'",
                   "needs.docs.outputs.tested == 'true'", "github.event_name == 'workflow_dispatch'",
                   "needs['test-shard'].result == 'success'", "needs.test.result == 'success'",
                   "needs.docs.outputs.browser != 'true'", "needs['console-e2e'].result == 'success'",
                   "!cancelled()"):
        assert needed in condition


def _review(sha: str, body: str, state: str = "COMMENTED", by: str = "OWNER") -> dict[str, str]:
    return {"commit_id": sha, "state": state, "author_association": by, "body": body, "submitted_at": "2026-12-24"}


def _gh(tools: Path, heads: dict[int, str], reviews: dict[int, list[dict[str, str]] | None] | None = None,
        cut: int = 0) -> dict[str, str]:
    """Подставной gh: последний коммит PR из `heads`, ревью через настоящий jq, по умолчанию «VERDICT: PASS».

    None вместо ревью — GitHub отказал; `cut` — номер PR, чей список оборвался после первой страницы."""
    known = {pr: [_review(sha, "VERDICT: PASS")] for pr, sha in heads.items()} | (reviews or {})
    for pr, found in known.items():
        if found is not None:
            (tools / f"reviews-{pr}.json").write_text(json.dumps(found), encoding="utf-8")
    at = tools.as_posix()
    cases = "".join(f"  */pulls/{pr}) echo {sha};;\n" for pr, sha in heads.items())
    gh = tools / "gh"
    gh.write_text(f'#!/usr/bin/env bash\necho "${{*//[[:space:]]/ }}" >> "{at}/calls"\n'
                  'if [ "$2" = --paginate ]; then pr="${3%/reviews}"; pr="${pr##*/}"\n'
                  f'  jq -r "$5" "{at}/reviews-$pr.json" && [ "$pr" != {cut} ]; exit; fi\n'
                  f'case "$2" in\n{cases}  *) exit 1;;\nesac\n', encoding="utf-8", newline="\n")
    gh.chmod(0o755)
    return dict(os.environ, PATH=f"{tools}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.skipif(not shutil.which("bash") or not shutil.which("jq"), reason="bash and jq required")
def test_release_train_takes_reviewed_commits_and_names_the_rest(repo, tmp_path_factory):
    git, commit, before, topic = repo
    git("checkout", "-qb", "conflict", before)
    conflict = commit("feature", "another text")
    git("checkout", "-qb", "second", before)
    second = commit("second")
    git("checkout", "-q", "master")
    remote = tmp_path_factory.mktemp("remote") / "origin.git"
    subprocess.check_call(["git", "clone", "-q", "--bare", ".", str(remote)])
    # refs/pull не участвует: он отстаёт, у #4 API называет другой коммит, о #5 не отвечает.
    gh = _gh(tmp_path_factory.mktemp("tools"), {1: topic, 2: conflict, 3: second, 4: second})
    out = subprocess.check_output(
        ["bash", (VERA / "scripts/release_train.sh").as_posix(), f"1:{topic}", f"2:{conflict}",
         f"3:{second}", f"4:{topic}", f"5:{topic}"],
        env=dict(gh, TRAIN_REMOTE=str(remote), TRAIN_DRY_RUN="1"), text=True)
    skipped, taken = out.split("Вошли:")
    assert "#2: конфликт" in skipped and "#4: ветка сдвинулась" in skipped and "#5: ветка" in skipped
    assert f"#1 @ {topic}" in taken and f"#3 @ {second}" in taken and "#2" not in taken
    assert git("rev-parse", "--abbrev-ref", "HEAD").startswith("release/")
    assert git("status", "--porcelain") == ""
    assert (Path.cwd() / "second").exists() and (Path.cwd() / "feature").read_text() == "x"


@pytest.mark.skipif(not shutil.which("bash") or not shutil.which("jq"), reason="bash and jq required")
def test_release_train_shows_reviews_and_pushes_nothing_when_a_gate_fails(repo, tmp_path_factory):
    git, _, _, topic = repo
    remote = tmp_path_factory.mktemp("remote") / "origin.git"
    subprocess.check_call(["git", "clone", "-q", "--bare", ".", str(remote)])
    branches = git("--git-dir", str(remote), "branch", "--list")
    tools = tmp_path_factory.mktemp("tools")
    env = _gh(tools, {1: topic})
    # В пробном репозитории нет vera3/scripts/ci_gate_*.sh, поэтому быстрые проверки падают.
    done = subprocess.run(
        ["bash", (VERA / "scripts/release_train.sh").as_posix(), f"1:{topic}"], text=True, capture_output=True,
        env=dict(env, TRAIN_REMOTE=str(remote)))
    assert done.returncode == 1
    assert "PASS 2026-12-24 VERDICT: PASS" in done.stdout and "не отправлена" in done.stdout
    calls = (tools / "calls").read_text().splitlines()
    assert len(calls) == 2 and calls[0].endswith("pulls/1 --jq .head.sha") and "pulls/1/reviews" in calls[1]
    assert topic in calls[1]
    assert git("--git-dir", str(remote), "branch", "--list") == branches


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq required")
def test_release_train_takes_nothing_without_an_exact_pass(repo, tmp_path_factory):
    _, _, before, topic = repo
    remote = tmp_path_factory.mktemp("remote") / "origin.git"
    subprocess.check_call(["git", "clone", "-q", "--bare", ".", str(remote)])
    passed = _review(topic, "VERDICT: PASS")
    reviews = {
        1: None,
        2: [passed],
        3: [],
        4: [_review(before, "VERDICT: PASS")],
        5: [passed, _review(topic, "Docs are fine.\nBLOCK release-train change")],
        6: [_review(topic, "VERDICT: PASS", by="NONE")],
        7: [passed, _review(topic, "", state="CHANGES_REQUESTED")],
        8: [_review(topic, "VERDICT: PASS", state="DISMISSED")],
        9: [_review(topic, "VERDICT: BLOCK"), _review(topic, "Прежний BLOCK снят.\r\nVERDICT: PASS\r\n"),
            _review(topic, "CI is green")],
        10: [_review(topic, "not CODE PASS yet, waiting for VERDICT: PASS")],
        11: [_review(topic, "> VERDICT: PASS\nthis was for the old commit")],
        12: [_review(topic, "VERDICT: PASS\nVERDICT: BLOCK")],
    }
    env = _gh(tmp_path_factory.mktemp("tools"), dict.fromkeys(reviews, topic), reviews, cut=2)
    out = subprocess.check_output(
        ["bash", (VERA / "scripts/release_train.sh").as_posix(), *(f"{pr}:{topic}" for pr in reviews)],
        env=dict(env, TRAIN_REMOTE=str(remote), TRAIN_DRY_RUN="1"), text=True)
    skipped, taken = out.split("Вошли:")
    assert "#1: ревью не прочитаны" in skipped and "#2: ревью не прочитаны" in skipped
    for pr in (3, 4, 6, 8, 10, 11):
        assert f"#{pr}: последнее решение по {topic} — нет" in skipped
    for pr in (5, 7, 12):
        assert f"#{pr}: последнее решение по {topic} — BLOCK" in skipped
    assert "BLOCK 2026-12-24 Docs are fine. BLOCK release-train change" in skipped
    assert [line for line in taken.splitlines() if line.startswith("- #")] == [f"- #9 @ {topic}"]


@pytest.mark.skipif(not shutil.which("bash") or not shutil.which("jq"), reason="bash and jq required")
def test_release_train_keeps_deferred_migrations_for_after_the_merge(repo, tmp_path_factory):
    git, commit, before, _ = repo
    git("checkout", "-qb", "migrations", before)
    (Path.cwd() / "vera3/infra/migrations").mkdir(parents=True)
    commit("vera3/infra/migrations/200_now.sql", "SELECT 1;\n")
    commit("vera3/infra/migrations/199_expired.sql", "-- deferred-until: 2020-01-01\nSELECT 1;\n")
    topic = commit("vera3/infra/migrations/201_later.sql", "-- deferred-until: 2099-01-01\nSELECT 1;\n")
    git("checkout", "-q", "master")
    remote = tmp_path_factory.mktemp("remote") / "origin.git"
    subprocess.check_call(["git", "clone", "-q", "--bare", ".", str(remote)])
    out = subprocess.check_output(
        ["bash", (VERA / "scripts/release_train.sh").as_posix(), f"1:{topic}"], text=True,
        env=dict(_gh(tmp_path_factory.mktemp("tools"), {1: topic}), TRAIN_REMOTE=str(remote), TRAIN_DRY_RUN="1"))
    first, later = out.split("Отложенные миграции")
    assert "200_now.sql" in first and "199_expired.sql" in first and "201_later.sql" not in first
    assert "201_later.sql" in later and "200_now.sql" not in later


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")
@pytest.mark.parametrize(("code", "words"), [("12", "вернулся на прошлую версию"), ("22", "на проде прошлая"),
                                             ("21", "ВОЗВРАТ НЕ УДАЛСЯ"), ("18", "надо проверить")])
def test_failed_deploy_says_what_runs_and_what_to_revert(tmp_path, code, words):
    workflow = yaml.safe_load((VERA.parent / ".github/workflows/deploy.yml").read_text(encoding="utf-8"))
    step = next(s for s in workflow["jobs"]["deploy"]["steps"] if s.get("id") == "failed")
    assert step["if"] == "failure()"
    subprocess.run(["bash", "-e", "-c", step["run"]], check=True, env=dict(
        os.environ, CODE=code, GITHUB_SHA=SHA,
        GITHUB_OUTPUT=(tmp_path / "output").as_posix(), GITHUB_STEP_SUMMARY=(tmp_path / "summary").as_posix()))
    summary = (tmp_path / "summary").read_text(encoding="utf-8")
    assert words in summary and not (tmp_path / "output").exists()
    assert f"git revert -m 1 {SHA}" in summary


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")
@pytest.mark.parametrize("code", ["15", "17", "19", "24", "255", ""])
def test_stop_the_change_did_not_cause_asks_for_a_retry(tmp_path, code):
    workflow = yaml.safe_load((VERA.parent / ".github/workflows/deploy.yml").read_text(encoding="utf-8"))
    step = next(s for s in workflow["jobs"]["deploy"]["steps"] if s.get("id") == "failed")
    subprocess.run(["bash", "-e", "-c", step["run"]], check=True, env=dict(
        os.environ, CODE=code, GITHUB_SHA=SHA,
        GITHUB_OUTPUT=(tmp_path / "output").as_posix(), GITHUB_STEP_SUMMARY=(tmp_path / "summary").as_posix()))
    assert re.fullmatch(r"outside=\S.+\n", (tmp_path / "output").read_text(encoding="utf-8"))
    summary = (tmp_path / "summary").read_text(encoding="utf-8")
    assert "Отменять слияние не нужно" in summary and "git revert" not in summary
