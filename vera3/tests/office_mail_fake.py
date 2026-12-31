"""Подставной GitHub и письма Gmail для тестов приёма почты (unit и PG)."""
from __future__ import annotations

import re

import httpx
from vera_shared.db.models import EventRow
from vera_shared.timeutil import utc_naive_now

REPO = "zapleoceo/muai"
SHA = "ab" * 20
PR_URL = f"https://github.com/{REPO}/pull/191"
MAILBOX = "me@example.com"


def mail_meta(run_id: int, repo: str = REPO) -> tuple[dict, str]:
    meta = {"from": "GitHub <notifications@github.com>",
            "subject": f"[{repo}] PR run failed: CI - fix things ({SHA[:7]})"}
    return meta, (f"View results: https://github.com/{repo}/actions/runs/{run_id}\r\n"
                  "Jobs:\r\n  * mail-says-this failed (2 annotations)\r\n")


def run_body(run_id: int, conclusion: str = "failure", attempt: int = 1) -> dict:
    return {"id": run_id, "run_attempt": attempt, "status": "completed", "name": "CI",
            "conclusion": conclusion, "head_sha": SHA, "head_branch": "fix/things",
            "event": "pull_request", "workflow_id": 7, "pull_requests": [{"number": 191}],
            "run_number": run_id, "repository": {"full_name": REPO}, "head_repository": {"full_name": REPO}}


def release_run(run_id: int, conclusion: str = "failure", attempt: int = 1) -> dict:
    """A run on the default branch can open an incident even without a source card."""
    return {**run_body(run_id, conclusion, attempt), "event": "push", "head_branch": "master"}


class FakeGithub:
    """runs — тела прогонов; broken — прогоны, отвечающие 404; limited — общий лимит;
    no_jobs — у прогонов нет списка заданий."""

    def __init__(self) -> None:
        self.runs: dict[int, dict] = {}
        self.attempts: dict[tuple[int, int], dict] = {}
        self.broken: set[int] = set()
        self.newest: dict | None = None
        self.limited = False
        self.no_jobs = False  # прогон не запустился: списка заданий нет
        self.calls = 0

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            self.calls += 1
            if self.limited:
                return httpx.Response(403, headers={"x-ratelimit-remaining": "0"},
                                      json={"message": "rate limit"})
            path = request.url.path
            if path.endswith("/runs") and "/workflows/" in path:
                return httpx.Response(200, json={"workflow_runs": [self.newest] if self.newest
                                                 else []})
            if "/pulls/" in path:
                return httpx.Response(200, json={"state": "open", "merged_at": None,
                                                 "head": {"sha": (self.newest or {}).get("head_sha", SHA)}})
            if path.endswith("/pulls"):
                return httpx.Response(200, json=[])
            if path.endswith("/jobs") and self.no_jobs:
                return httpx.Response(404, json={"message": "Not Found"})
            if path.endswith("/jobs"):
                number = int(re.search(r"/runs/(\d+)", path)[1])
                attempt = int(re.search(r"/attempts/(\d+)", path)[1])
                run = self.attempts.get((number, attempt)) or self.runs.get(number) or self.newest or {}
                identity = {"run_id": number, "run_attempt": attempt, "head_sha": run.get("head_sha"),
                            "status": "completed"}
                result = "success" if run.get("conclusion") == "success" else "failure"
                return httpx.Response(200, json={"total_count": 2, "jobs": [
                    {"id": 1, "name": "test", "conclusion": result, **identity},
                    {"id": 2, "name": "docs", "conclusion": "success", **identity}]})
            run_id = int(re.search(r"/runs/(\d+)", path)[1])
            if run_id in self.broken:
                return httpx.Response(404, json={"message": "Not Found"})
            number = re.search(r"/attempts/(\d+)$", path)
            if number and (attempt := self.attempts.get((run_id, int(number[1])))):
                return httpx.Response(200, json=attempt)
            return httpx.Response(200, json=self.runs[run_id])
        return httpx.MockTransport(handle)


async def add_mail(db, run_id: int, gmail_id: str, *, meta: dict | None = None,
                   text: str | None = None, repo: str = REPO, account: str = MAILBOX) -> int:
    m, t = mail_meta(run_id, repo)
    async with db() as s:
        row = EventRow(source="gmail", source_event_id=gmail_id, account=account,
                       content_text=text if text is not None else t, metadata_=meta or m,
                       occurred_at=utc_naive_now())
        s.add(row)
        await s.flush()
        return row.id
