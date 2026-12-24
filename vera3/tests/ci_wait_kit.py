"""GitHub для ожидания CI: PR, прогоны разных workflow с попытками и заданиями, отказы."""
from __future__ import annotations

import re

import httpx
from dashboard import ci_waits
from dashboard.console import office_qa_github
from vera_shared.office.mail_intake import ci_github

SHA, NEW = "a" * 40, "b" * 40
CI = {"repo": "muai", "pr": 697, "check": "test"}
JOBS = re.compile(r"[^/]+/actions/runs/(\d+)/attempts/(\d+)/jobs")


def ci_run(*attempts: dict[str, str | None], number: int = 1, status: str = "completed", workflow: str = "deploy",
           event: str = "pull_request", repo: str = "muai") -> dict:
    """Прогон: по словарю «задание → итог» на каждую попытку, последняя идёт сейчас. Без них — зелёный test."""
    attempts = attempts or ({"test": "success"},)
    return {"id": number, "run_number": number, "run_attempt": len(attempts), "status": status, "event": event,
            "head_sha": SHA, "head_repository": {"full_name": f"zapleoceo/{repo}"},
            "path": f".github/workflows/{workflow}.yml", "attempts": attempts}


class GitHub:
    def __init__(self) -> None:
        self.head, self.runs, self.refuse, self.calls = SHA, [], None, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/repos/zapleoceo/")
        self.calls.append(path)
        if isinstance(self.refuse, Exception):
            raise self.refuse
        if self.refuse:
            return self.refuse
        if "/pulls/" in path:
            return httpx.Response(200, json={"head": {"sha": self.head}})
        if asked := JOBS.fullmatch(path):
            number, attempt = map(int, asked.groups())
            jobs = next(run for run in self.runs if run["id"] == number)["attempts"][attempt - 1]
            return httpx.Response(200, json={"total_count": len(jobs), "jobs": [
                {"name": name, "conclusion": conclusion} for name, conclusion in jobs.items()]})
        assert path.endswith("/actions/runs") and request.url.params["head_sha"] == SHA
        event = request.url.params.get("event")
        return httpx.Response(200, json={"workflow_runs": [r for r in self.runs if event in (None, r["event"])]})


def fake_github(monkeypatch) -> GitHub:
    fake, client = GitHub(), ci_github.client
    monkeypatch.setattr(ci_github, "client", lambda: client(httpx.MockTransport(fake)))
    monkeypatch.setattr(office_qa_github, "_blocked_until", 0.0)
    monkeypatch.setattr(ci_waits, "_asked", {})
    return fake
