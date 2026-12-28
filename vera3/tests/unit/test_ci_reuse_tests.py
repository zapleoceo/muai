"""Production may reuse the required premerge checks for the exact tested tree."""
from __future__ import annotations

import json
import os
import runpy
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

VERA = Path(__file__).resolve().parents[2]
SCRIPT = VERA / "scripts" / "ci_reuse_tests.py"
module = runpy.run_path(str(SCRIPT))
head_of, already_tested = module["tested_head"], module["already_tested"]
NOW = datetime(2026, 12, 24, 12, tzinfo=UTC)
REPO, SHA, TREE = "owner/repo", "a" * 40, "d" * 40
JOBS = ["typecheck", *module["REQUIRED"]]
CORE_JOBS = [{"name": name, "conclusion": "success"} for name in module["CORE_JOBS"]]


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


def test_merge_commit_with_the_same_tree_names_the_tested_commit(repo):
    git, _, before, topic = repo
    git("merge", "-q", "--no-ff", "-m", "release", topic)
    assert head_of(git("rev-parse", "HEAD"), before) == topic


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


def test_squash_moved_master_and_edited_merge_run_every_test(repo):
    git, commit, before, topic = repo
    git("merge", "-q", "--squash", topic)
    git("commit", "-qm", "squash")
    assert head_of(git("rev-parse", "HEAD"), before) is None
    git("reset", "-q", "--hard", before)
    git("merge", "-q", "--no-ff", "--no-commit", topic)
    (Path.cwd() / "feature").write_text("changed while merging")
    git("add", ".")
    git("commit", "-qm", "edited")
    assert head_of(git("rev-parse", "HEAD"), before) is None
    git("reset", "-q", "--hard", before)
    moved = commit("other")
    git("merge", "-q", "--no-ff", "-m", "release", topic)
    head = git("rev-parse", "HEAD")
    assert head_of(head, moved) is None
    assert head_of(head, before) is None


def api(run=None, jobs=None, trees=(TREE,), missing=0, *, runs_count=1, copies=1, artifacts_missing=0):
    entry = {"id": 7, "event": "pull_request", "conclusion": "success", "head_sha": SHA,
             "path": ".github/workflows/deploy.yml", "head_branch": "release/1",
             "head_repository": {"full_name": REPO}, "updated_at": "2026-12-24T11:00:00Z"}
    entry.update(run or {})
    listed = [{"name": name, "conclusion": "success"} for name in JOBS] if jobs is None else jobs

    def fetch(path):
        if path.endswith("/jobs?per_page=100"):
            return {"total_count": len(listed) + missing, "jobs": listed}
        if path.endswith("/artifacts?per_page=100"):
            names = ["coverage-1", *(f"tested-tree-{tree}" for tree in trees)]
            return {"total_count": len(names) + artifacts_missing, "artifacts": [{"name": name} for name in names]}
        return {"total_count": runs_count, "workflow_runs": [entry] * copies}
    return fetch


def test_green_release_run_is_reused():
    assert already_tested(REPO, SHA, TREE, api(), NOW)


@pytest.mark.parametrize("run", [
    {"conclusion": "failure"}, {"conclusion": None}, {"event": "push"}, {"head_sha": "b" * 40},
    {"path": ".github/workflows/other.yml"}, {"head_branch": "claude/x"},
    {"head_repository": {"full_name": "fork/repo"}}, {"head_repository": None},
    {"updated_at": (NOW - timedelta(hours=25)).isoformat()},
])
def test_any_other_run_is_not_a_proof(run):
    assert not already_tested(REPO, SHA, TREE, api(run), NOW)


@pytest.mark.parametrize("name", module["REQUIRED"])
def test_a_missing_skipped_or_doubled_job_is_not_a_proof(name):
    jobs = [{"name": job, "conclusion": "skipped" if job == name else "success"} for job in JOBS]
    green = [{**job, "conclusion": "success"} for job in jobs]
    for listing in (jobs, [job for job in green if job["name"] != name],
                    [*green, {"name": name, "conclusion": "success"}]):
        assert not already_tested(REPO, SHA, TREE, api(jobs=listing), NOW)


def test_a_cut_listing_or_another_tree_is_not_a_proof():
    assert not already_tested(REPO, SHA, TREE, api(missing=1), NOW)
    for trees in ((), ("e" * 40,), (TREE, "e" * 40)):
        assert not already_tested(REPO, SHA, TREE, api(trees=trees), NOW)


@pytest.mark.parametrize(("suffix", "all_jobs", "browser_required", "expected"), [
    ("-browser", True, True, True),
    ("-browser", True, False, True),
    ("-browser", False, False, False),
    ("-no-browser", False, False, True),
    ("-no-browser", False, True, False),
    ("-no-browser", True, True, False),
    ("", True, False, False),
])
def test_explicit_profile_on_a_same_repo_topic_branch(suffix, all_jobs, browser_required, expected):
    fetch = api({"head_branch": "claude/x"}, jobs=None if all_jobs else CORE_JOBS, trees=(TREE + suffix,))
    assert already_tested(REPO, SHA, TREE, fetch, NOW, browser_required=browser_required) is expected


def test_legacy_release_proof_always_requires_browser_jobs():
    assert already_tested(REPO, SHA, TREE, api(), NOW, browser_required=False)
    assert not already_tested(REPO, SHA, TREE, api(jobs=CORE_JOBS), NOW, browser_required=False)


@pytest.mark.parametrize("missing_job", module["CORE_JOBS"])
def test_no_browser_proof_still_requires_every_core_job(missing_job):
    jobs = [job for job in CORE_JOBS if job["name"] != missing_job]
    fetch = api(jobs=jobs, trees=(TREE + "-no-browser",))
    assert not already_tested(REPO, SHA, TREE, fetch, NOW, browser_required=False)


@pytest.mark.parametrize("fixture_args", [
    {"run": {"head_repository": {"full_name": "fork/repo"}}},
    {"runs_count": 2},
    {"runs_count": 2, "copies": 2},
    {"artifacts_missing": 1},
    {"trees": (TREE + "-no-browser", TREE + "-no-browser")},
    {"trees": (TREE + "-no-browser", TREE + "-browser")},
    {"trees": (TREE + "-no-browser", TREE)},
    {"trees": (TREE + "-unknown",)},
])
def test_an_incomplete_or_ambiguous_profile_is_not_a_proof(fixture_args):
    options = {"jobs": CORE_JOBS, "trees": (TREE + "-no-browser",)} | fixture_args
    assert not already_tested(REPO, SHA, TREE, api(**options), NOW, browser_required=False)


@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_cli_answers_false_when_it_cannot_prove(repo, event):
    git, _, before, topic = repo
    git("merge", "-q", "--no-ff", "-m", "release", topic)
    env = dict(os.environ, CI_EVENT=event, CI_HEAD=git("rev-parse", "HEAD"), CI_BEFORE=before)
    env.pop("GITHUB_REPOSITORY", None)
    answer = subprocess.check_output([sys.executable, str(SCRIPT)], env=env, text=True)
    assert answer.strip() == "false"


@pytest.mark.parametrize(("flag", "answer"), [(None, "false"), ("true", "false"),
                                              ("false", "true"), ("False", "false")])
def test_cli_requires_browser_unless_the_push_explicitly_allows_no_browser(monkeypatch, capsys, flag, answer):
    fetch = api({"updated_at": datetime.now(UTC).isoformat()}, jobs=CORE_JOBS, trees=(TREE + "-no-browser",))
    main = module["main"]
    monkeypatch.setitem(main.__globals__, "tested_head", lambda *_: SHA)
    monkeypatch.setitem(main.__globals__, "_git", lambda *_: TREE)
    monkeypatch.setitem(main.__globals__, "_fetch", fetch)
    for key, value in {"CI_EVENT": "push", "CI_HEAD": "merge", "CI_BEFORE": "base", "GITHUB_REPOSITORY": REPO}.items():
        monkeypatch.setenv(key, value)
    if flag is None:
        monkeypatch.delenv("CI_BROWSER_REQUIRED", raising=False)
    else:
        monkeypatch.setenv("CI_BROWSER_REQUIRED", flag)
    main()
    assert capsys.readouterr().out.strip() == answer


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


def test_deploy_needs_the_proof_or_every_green_test():
    workflow = yaml.safe_load(
        (VERA.parent / ".github/workflows/deploy.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    assert jobs["test-shard"]["if"] == "needs.docs.outputs.full == 'true'"
    browser_matrix = jobs["console-e2e"]["strategy"]["matrix"]["shard"]
    assert browser_matrix == "${{ fromJSON(needs.docs.outputs.full_browser == 'true' && '[1,2,3,4,5]' || '[1]') }}"
    expected = [f"test-shard ({n})" for n in jobs["test-shard"]["strategy"]["matrix"]["shard"]]
    expected.extend(f"console-e2e ({n})" for n in range(1, 6))
    assert [name for name in module["REQUIRED"] if "(" in name] == expected
    condition = jobs["deploy"]["if"]
    for needed in ("needs.docs.result == 'success'", "needs.quality.result == 'success'",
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
                  f'case "$2" in\n{cases}  *) exit 1;;\nesac\n', encoding="utf-8")
    gh.chmod(0o755)
    return dict(os.environ, PATH=f"{tools}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")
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


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")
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


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")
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


def test_affected_receipt_requires_exact_scope_tree_and_green_job():
    profile = "affected-" + "a" * 64
    jobs = [*CORE_JOBS, {"name": "console-e2e (1)", "conclusion": "success"}]
    receipt = TREE + "-" + profile
    fetch = api({"run_attempt": 1}, jobs=jobs, trees=(receipt,))
    assert already_tested(REPO, SHA, TREE, fetch, NOW, browser_profile=profile)
    assert not already_tested(REPO, SHA, TREE, fetch, NOW)
    assert not already_tested(REPO, SHA, TREE, fetch, NOW, browser_profile="affected-" + "b" * 64)
    assert not already_tested(REPO, SHA, "e" * 40, fetch, NOW, browser_profile=profile)
    assert not already_tested(REPO, SHA, TREE, api({"run_attempt": 1}, jobs=CORE_JOBS, trees=(receipt,)), NOW, browser_profile=profile)
    assert not already_tested(REPO, SHA, TREE, api({"run_attempt": 2}, jobs=jobs, trees=(receipt,)), NOW, browser_profile=profile)
