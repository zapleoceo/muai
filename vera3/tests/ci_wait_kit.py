"""GitHub для ожидания CI: PR, проверки коммита и отказы."""
from __future__ import annotations

import httpx
from dashboard import ci_waits
from vera_shared.office.mail_intake import ci_github

SHA, NEW = "a" * 40, "b" * 40
CI = {"repo": "muai", "pr": 697, "check": "test"}


def check_run(number: int = 1, status: str = "completed", conclusion: str | None = "success",
              name: str = "test") -> dict:
    return {"id": number, "name": name, "status": status, "conclusion": conclusion}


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
        assert path.endswith(f"/commits/{SHA}/check-runs")
        return httpx.Response(200, json={"check_runs": self.runs})


def fake_github(monkeypatch) -> GitHub:
    fake, client = GitHub(), ci_github.client
    monkeypatch.setattr(ci_github, "client", lambda: client(httpx.MockTransport(fake)))
    monkeypatch.setattr(ci_waits, "_asked", {})
    return fake
