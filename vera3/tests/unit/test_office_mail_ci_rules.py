"""Разбор письма GitHub о падении прогона и чистые правила ветки CI."""
from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from vera_shared.office.mail_intake import ci_github
from vera_shared.office.mail_intake.ci_github import RunFacts
from vera_shared.office.mail_intake.ci_mail import CiMail, parse_ci_mail
from vera_shared.office.mail_intake.ci_rules import (
    card_refs,
    card_title,
    ci_key,
    concerns,
    live_holder,
    next_action,
    project_of,
    refers_to,
    skip_reason,
    summary,
    targets,
    task_id_for,
)
from vera_shared.timeutil import utc_naive_now

SHA = "d8a8bd9" + "0" * 33
META = {"from": "Dmitriy Testov <notifications@github.com>",
        "subject": "[zapleoceo/muai] PR run failed: Deploy vera3 to Hetzner - "
                   "fix(telegram-duet): reaction rules (d8a8bd9)"}
TEXT = ("[zapleoceo/muai] Deploy vera3 to Hetzner workflow run\r\n\r\n"
        "View results: https://github.com/zapleoceo/muai/actions/runs/49178270406\r\n\r\n"
        "Jobs:\r\n  * docs succeeded (0 annotations)\r\n  * test failed (4 annotations)\r\n"
        "  * build skipped (0 annotations)\r\n  * e2e timed out (1 annotation)\r\n")


def run(**kw) -> RunFacts:
    base = {"repo": "zapleoceo/muai", "run_id": 49178270406, "run_attempt": 1,
            "status": "completed", "conclusion": "failure", "head_sha": SHA,
            "head_branch": "fix/duet", "event": "pull_request", "workflow_id": 7,
            "pr_numbers": (191,), "name": "Deploy vera3 to Hetzner"}
    return RunFacts(**{**base, **kw})


def test_real_github_mail_gives_only_repo_and_run():
    assert parse_ci_mail(META, TEXT) == CiMail("zapleoceo/muai", 49178270406)


def test_push_run_subject_and_foreign_or_spoofed_mail():
    push = {**META, "subject": "[zapleoceo/AIbroker] Run failed: CI - feat/voice (452eaa9)"}
    text = "https://github.com/zapleoceo/AIbroker/actions/runs/123"
    assert parse_ci_mail(push, text) == CiMail("zapleoceo/aibroker", 123)
    assert parse_ci_mail({**META, "from": "someone@example.com"}, TEXT) is None
    for spoof in ("x <notifications@github.com.evil.example>",
                  "notifications@github.com <attacker@evil.example>",
                  "evil-notifications@github.com",
                  "someone@example.com, GitHub <notifications@github.com>",
                  "GitHub <notifications@github.com"):
        assert parse_ci_mail({**META, "from": spoof}, TEXT) is None, spoof
    assert parse_ci_mail({**META, "subject": "Re: lunch"}, TEXT) is None
    assert parse_ci_mail({**META, "from": "notifications@github.com"}, TEXT)
    assert parse_ci_mail({**META, "from": '"Last, First" <notifications@github.com>'}, TEXT)
    assert parse_ci_mail(META, "no link here") is None
    other_repo = "https://github.com/evil/repo/actions/runs/1"
    assert parse_ci_mail(META, other_repo) is None
    assert parse_ci_mail(None, TEXT) is None


def test_skip_reasons():
    assert skip_reason(run(), None) is None
    assert skip_reason(run(status="in_progress"), None) == "pending"
    assert skip_reason(run(conclusion="success"), None) == "succeeded"
    for other in ("cancelled", "action_required", "stale", "neutral", "skipped", None):
        assert skip_reason(run(conclusion=other), None) == "not_failure"
    assert skip_reason(run(conclusion="timed_out"), None) is None
    assert skip_reason(run(conclusion="startup_failure"), None) is None
    green = run(run_id=2, conclusion="success")
    assert skip_reason(run(conclusion="startup_failure"), green) == "superseded_by_green"
    assert skip_reason(run(), green) == "superseded_by_green"
    assert skip_reason(run(), run()) is None
    assert skip_reason(run(), run(run_id=3, conclusion="failure")) is None


def test_refs_match_pr_run_and_commit_in_any_spelling():
    wanted = targets(run(), (191,))
    assert refers_to([{"kind": "url", "ref": "https://github.com/zapleoceo/muai/pull/191"}],
                     wanted)
    assert refers_to([{"ref": "https://GitHub.com/zapleoceo/muai/pull/191/files#diff"}], wanted)
    assert refers_to([{"ref": "https://github.com/zapleoceo/muai/actions/runs/49178270406/"}],
                     wanted)
    assert refers_to([{"ref": f"https://github.com/zapleoceo/muai/commit/{SHA}"}], wanted)
    assert not refers_to([{"ref": "https://github.com/zapleoceo/muai/pull/19"}], wanted)
    assert not refers_to([{"ref": "https://github.com/zapleoceo/sim/pull/191"}], wanted)
    assert not refers_to(None, wanted)
    assert not refers_to(["junk", {"ref": 5}], wanted)


def test_names_and_holder():
    now = utc_naive_now()
    assert ci_key(run()) == f"ci:zapleoceo/muai:49178270406:1:{SHA}"
    assert task_id_for(run(), (191,)) == "ci-muai-pr191-49178270406"
    assert task_id_for(run(head_branch="Master"), ()) == "ci-muai-master-49178270406"
    assert (project_of("zapleoceo/muai"), project_of("zapleoceo/other")) == ("Vera", "other")
    assert live_holder("claude", now + timedelta(minutes=5), now) == "claude"
    assert live_holder("claude", now - timedelta(minutes=5), now) is None
    assert live_holder(None, now + timedelta(minutes=5), now) is None


def test_room_text_is_built_from_api_facts_only():
    text = summary(run(), (191,), ("test",))
    assert "PR #191" in text and "Deploy vera3 to Hetzner" in text and "test" in text
    assert "/actions/runs/49178270406/attempts/1" in text and "failure" in text
    assert card_title(run(), (191,)) == "Упал CI: zapleoceo/muai PR #191 — Deploy vera3 to Hetzner"


def test_trust_lists_come_from_env_with_office_repos_by_default(monkeypatch):
    from vera_shared.office.mail_intake import trust
    monkeypatch.setenv("OFFICE_MAIL_REPOS", "")
    monkeypatch.setenv("OFFICE_MAIL_ACCOUNTS", " Me@Example.com ,")
    assert trust.office_repos() == {"zapleoceo/muai", "zapleoceo/aibroker", "zapleoceo/sim"}
    assert trust.trusted_mailbox("me@example.com") and not trust.trusted_mailbox(None)
    monkeypatch.setenv("OFFICE_MAIL_REPOS", "a/b")
    monkeypatch.delenv("OFFICE_MAIL_ACCOUNTS")
    assert trust.office_repos() == {"a/b"} and not trust.trusted_mailbox("me@example.com")


def test_run_that_never_started_is_described_without_jobs():
    broken = run(conclusion="startup_failure", path=".github/workflows/deploy.yml")
    text = summary(broken, (191,), ())
    assert text.startswith("CI не запустился") and "startup_failure" in text
    assert "Файл: .github/workflows/deploy.yml" in text and "Упавшие задания" not in text
    assert card_title(broken, (191,)).startswith("CI не запустился: zapleoceo/muai PR #191")
    assert "файл workflow" in next_action(broken) and "файл workflow" not in next_action(run())


def test_same_workflow_and_branch_that_does_not_start_is_one_problem():
    broken = run(conclusion="startup_failure", path=".github/workflows/deploy.yml", head_branch="fix/a b")
    refs = card_refs(broken, ())
    assert refs[-1]["ref"].endswith("/actions/workflows/deploy.yml?query=branch%3Afix%2Fa%20b")

    def again(**kw):
        return run(**{"run_id": 5, "head_sha": "c" * 40, "conclusion": "startup_failure",
                      "path": broken.path, "head_branch": broken.head_branch, **kw})

    assert concerns(refs, again(), set())
    for other in ({"head_branch": "master"}, {"path": ".github/workflows/docs.yml"}, {"head_branch": None},
                  {"repo": "zapleoceo/sim"}, {"conclusion": "failure"}):
        assert not concerns(refs, again(**other), set()), other
    assert not concerns(["junk", {"ref": 5}], again(), set())
    assert concerns(refs, again(path=broken.path + "@feat/x"), set())
    assert not concerns(card_refs(again(path="a.yml@feat/x"), ()), again(path="b.yml@feat/x"), set())
    assert not any("/workflows/" in ref["ref"] for ref in card_refs(run(path=broken.path), ()))


def test_startup_wording_of_the_subject_is_accepted_only_as_a_run_failure():
    subject = "[zapleoceo/muai] Run failed at startup: .github/workflows/deploy.yml - master (d8a8bd9)"
    assert parse_ci_mail({**META, "subject": subject}, TEXT) == CiMail("zapleoceo/muai", 49178270406)
    assert parse_ci_mail({**META, "subject": subject.replace("at startup", "at lunch")}, TEXT) is None


@pytest.mark.asyncio
async def test_answer_that_is_not_json_counts_as_unavailable():
    page = httpx.MockTransport(lambda request: httpx.Response(200, text="<html>"))
    async with ci_github.client(page) as http:
        with pytest.raises(ci_github.GithubUnavailable):
            await ci_github.fetch_run(http, "zapleoceo/muai", 19)


def test_a_failure_after_the_merge_names_the_commit_to_revert():
    command = f"git revert -m 1 {SHA}"
    assert command in summary(run(event="push", head_branch="master"), (191,), ("deploy",))
    assert command not in summary(run(), (191,), ("deploy",))
    assert command not in summary(run(event="push", head_branch="fix/duet"), (), ("deploy",))


@pytest.mark.asyncio
@pytest.mark.parametrize("message,attempt,reverts", [
    ("Merge\n\nСлил сервер: office-release", 1, False), ("Merge\n\nСлил сервер: office-release", 2, True),
    ("Merge", 1, True), (None, 1, True)])
async def test_the_first_failure_of_a_server_merge_is_not_offered_for_revert(message, attempt, reverts):
    body = {"id": 5, "run_attempt": attempt, "status": "completed", "conclusion": "failure", "head_sha": SHA,
            "head_branch": "master", "event": "push", "workflow_id": 7,
            "head_commit": None if message is None else {"message": message}}
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=body))
    async with ci_github.client(transport) as http:
        text = summary(await ci_github.fetch_run(http, "zapleoceo/muai", 5), (191,), ("docs",))
    assert ("git revert" in text) is reverts
    assert ("ничего не отменяйте" in text) is not reverts


@pytest.mark.asyncio
async def test_stop_the_change_did_not_cause_is_not_offered_for_revert():
    jobs = [{"name": "deploy", "conclusion": "failure", "steps": [
        {"name": "Правка ни при чём: мало места на диске", "conclusion": "success"}]}]
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"jobs": jobs}))
    merged = run(event="push", head_branch="master")
    async with ci_github.client(transport) as http:
        names, outside = await ci_github.failed_jobs(http, merged)
    text = summary(merged, (191,), names, outside)
    assert (names, outside) == (("deploy",), "мало места на диске")
    assert "мало места на диске" in text and "Отменять правку не нужно" in text
    assert not any(word in text for word in ("Упал CI", "git revert"))
    assert card_title(merged, (191,), outside).startswith("Выкладка остановилась, правка ни при чём")
    assert "Правку не отменять" in next_action(merged, outside)
