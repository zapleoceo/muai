"""Production may skip tests only for the exact tree a release branch already passed."""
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
browser_needed = module["_browser_needed"]
NOW = datetime(2026, 12, 24, 12, tzinfo=UTC)
REPO, SHA, TREE = "owner/repo", "a" * 40, "d" * 40
JOBS = ["typecheck", *module["REQUIRED"]]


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


def api(run=None, jobs=None, trees=(TREE,), missing=0):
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
            return {"total_count": len(names), "artifacts": [{"name": name} for name in names]}
        return {"workflow_runs": [entry]}
    return fetch


def test_green_release_run_is_reused():
    assert already_tested(REPO, SHA, TREE, api(), NOW)


def test_a_non_browser_release_reuses_only_complete_python_and_proven_browser_skip():
    browser_jobs = set(module["BROWSER_JOBS"])
    python_jobs = [{"name": name, "conclusion": "success"} for name in JOBS if name not in browser_jobs]
    skipped = [*python_jobs, {"name": "console-e2e", "conclusion": "skipped"}]
    assert already_tested(REPO, SHA, TREE, api(jobs=skipped), NOW, browser=False)
    assert not already_tested(REPO, SHA, TREE, api(jobs=skipped), NOW)
    assert not already_tested(REPO, SHA, TREE, api(jobs=[job for job in skipped if job["name"] != "test"]),
                              NOW, browser=False)
    partial = [*python_jobs, {"name": "console-e2e (1)", "conclusion": "success"}]
    assert not already_tested(REPO, SHA, TREE, api(jobs=partial), NOW, browser=False)


@pytest.mark.parametrize(("path", "content", "expected"), [
    ("vera3/shared/vera_shared/room/task_wait.py", "value = 1\n", False),
    ("vera3/tests/unit/test_room.py", "def test_ok(): pass\n", False),
    ("vera3/services/dashboard/src/dashboard/console/static/js/views/tasks.js", "export {};\n", True),
    ("vera3/services/dashboard/src/dashboard/console/pages.py", "value = 1\n", True),
    ("vera3/tests/unit/test_unusual_name.py", "def test_ui(chromium): pass\n", True),
    ("vera3/scripts/ci_install.sh", "true\n", True),
])
def test_browser_plan_detects_changes_and_deletions(repo, path, content, expected):
    git, commit, before, _ = repo
    Path(path).parent.mkdir(parents=True)
    head = commit(path, content)
    assert browser_needed(before, head) is expected
    git("rm", path)
    git("commit", "-qm", "Remove file")
    assert browser_needed(head, git("rev-parse", "HEAD")) is expected


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")
@pytest.mark.parametrize(("event", "branch", "ui", "full", "browser"), [
    ("pull_request", "codex/backend", False, "false", "false"),
    ("pull_request", "codex/interface", True, "false", "true"),
    ("pull_request", "release/1", False, "true", "false"),
    ("pull_request", "release/2", True, "true", "true"),
    ("push", "", False, "true", "false"),
    ("workflow_dispatch", "", False, "true", "true"),
])
def test_workflow_plan_matches_pr_and_release_modes(repo, tmp_path, event, branch, ui, full, browser):
    git, commit, before, _ = repo
    path = "vera3/services/dashboard/src/dashboard/console/static/main.js" if ui else "vera3/worker.py"
    Path(path).parent.mkdir(parents=True)
    head = commit(path, "value = 1\n")
    scripts = Path("vera3/scripts")
    scripts.mkdir()
    for name in ("ci_diff_base.sh", "ci_reuse_tests.py"):
        shutil.copyfile(VERA / "scripts" / name, scripts / name)
    workflow = yaml.safe_load((VERA.parent / ".github/workflows/deploy.yml").read_text(encoding="utf-8"))
    plan = next(step["run"] for step in workflow["jobs"]["docs"]["steps"] if step.get("id") == "plan")
    output = tmp_path / "plan.txt"
    env = dict(os.environ, CI_EVENT=event, CI_HEAD_REF=branch, CI_HEAD=head, CI_BEFORE=before,
               CI_PR_BASE=before, CI_PR_HEAD="", GITHUB_REF="", GITHUB_OUTPUT=output.as_posix(),
               CI_LOCAL_PYTHON=Path(sys.executable).as_posix())
    subprocess.run(["bash", "-c", 'set -e; python3() { "$CI_LOCAL_PYTHON" "$@"; };\n' + plan],
                   check=True, env=env, capture_output=True)
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert values["full"] == full and values["browser"] == browser
    assert json.loads(values["collect"]) == ["test", "e2e-packages"][:2 if browser == "true" else 1]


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


@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_cli_answers_false_when_it_cannot_prove(repo, event):
    git, _, before, topic = repo
    git("merge", "-q", "--no-ff", "-m", "release", topic)
    env = dict(os.environ, CI_EVENT=event, CI_HEAD=git("rev-parse", "HEAD"), CI_BEFORE=before)
    env.pop("GITHUB_REPOSITORY", None)
    answer = subprocess.check_output([sys.executable, str(SCRIPT)], env=env, text=True)
    assert answer.strip() == "false"


def test_deploy_needs_the_proof_or_every_green_test():
    workflow = yaml.safe_load(
        (VERA.parent / ".github/workflows/deploy.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    assert "needs.docs.outputs.full == 'true'" in jobs["test-shard"]["if"]
    assert "needs.docs.outputs.full == 'true'" in jobs["collect"]["if"]
    assert "needs.docs.outputs.browser == 'true'" in jobs["console-e2e"]["if"]
    assert "needs.docs.outputs.full == 'false'" in jobs["test"]["if"]
    assert "needs['test-shard'].result == 'success'" in jobs["test"]["if"]
    expected = [f"{name} ({n})" for name in ("test-shard", "console-e2e")
                for n in jobs[name]["strategy"]["matrix"]["shard"]]
    assert [name for name in module["REQUIRED"] if "(" in name] == expected
    condition = jobs["deploy"]["if"]
    for needed in ("needs.docs.result == 'success'", "needs.quality.result == 'success'",
                   "needs['test-shard'].result == 'success'", "needs.test.result == 'success'",
                   "needs['console-e2e'].result == 'success'", "!cancelled()",
                   "needs.docs.outputs.browser == 'false' && needs['console-e2e'].result == 'skipped'"):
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
