"""Разбор письма GitHub о падении прогона и чистые правила ветки CI."""
from __future__ import annotations

from datetime import timedelta

from vera_shared.office.mail_intake.ci_github import RunFacts
from vera_shared.office.mail_intake.ci_mail import parse_ci_mail
from vera_shared.office.mail_intake.ci_rules import (
    ci_key,
    live_holder,
    project_of,
    refers_to,
    skip_reason,
    targets,
    task_id_for,
)
from vera_shared.timeutil import utc_naive_now

SHA = "d8a8bd9" + "0" * 33
META = {"from": "Dmitriy Zaporozhets <notifications@github.com>",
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
            "pr_numbers": (191,)}
    return RunFacts(**{**base, **kw})


def test_real_github_mail_is_parsed():
    ci = parse_ci_mail(META, TEXT)
    assert ci is not None
    assert (ci.repo, ci.run_id, ci.short_sha, ci.is_pr) == (
        "zapleoceo/muai", 49178270406, "d8a8bd9", True)
    assert ci.workflow == "Deploy vera3 to Hetzner"
    assert ci.failed_jobs == ("test", "e2e")


def test_push_run_subject_and_foreign_mail():
    push = {**META, "subject": "[zapleoceo/AIbroker] Run failed: CI - feat/voice (452eaa9)"}
    text = "https://github.com/zapleoceo/AIbroker/actions/runs/123"
    ci = parse_ci_mail(push, text)
    assert ci is not None and (ci.repo, ci.is_pr, ci.run_id) == ("zapleoceo/aibroker", False, 123)
    assert parse_ci_mail({**META, "from": "someone@example.com"}, TEXT) is None
    assert parse_ci_mail({**META, "subject": "Re: lunch"}, TEXT) is None
    assert parse_ci_mail(META, "no link here") is None
    other_repo = "https://github.com/evil/repo/actions/runs/1"
    assert parse_ci_mail(META, other_repo) is None
    assert parse_ci_mail(None, TEXT) is None


def test_skip_reasons():
    assert skip_reason(run(), None) is None
    assert skip_reason(run(status="in_progress"), None) == "pending"
    assert skip_reason(run(conclusion="success"), None) == "not_failure"
    assert skip_reason(run(conclusion="cancelled"), None) == "not_failure"
    assert skip_reason(run(conclusion="timed_out"), None) is None
    green = run(run_id=2, conclusion="success")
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
    assert ci_key(run()) == "ci:zapleoceo/muai:49178270406:1"
    assert task_id_for(run(), (191,)) == "ci-muai-pr191-49178270406"
    assert task_id_for(run(head_branch="Master"), ()) == "ci-muai-master-49178270406"
    assert (project_of("zapleoceo/muai"), project_of("zapleoceo/other")) == ("Vera", "other")
    assert live_holder("claude", now + timedelta(minutes=5), now) == "claude"
    assert live_holder("claude", now - timedelta(minutes=5), now) is None
    assert live_holder(None, now + timedelta(minutes=5), now) is None
