"""HTTP-слой коннектора `vera/github`: запросы к GitHub, свои тексты ошибок, хвост лога CI.

Токен уходит только на `https://api.github.com`. Редиректы сами не выполняются. Единственное
исключение — лог джоба: GitHub отвечает ссылкой на своё хранилище, и её забирает отдельный
клиент без токена, только по https и только с хостов логов GitHub Actions.
"""
from __future__ import annotations

import re
from typing import Any

import httpx

from vera_hub.github_args import OWNER, Request

API = "https://api.github.com"
MAX_BODY = 10_000_000
MAX_LOG = 100_000_000  # байт лога, которые читаются потоком ради хвоста; в памяти — только хвост
MAX_PAGES = 10
TIMEOUT = httpx.Timeout(25, connect=5)
BAD_SHAPE = "GitHub answer has an unexpected shape."
# хосты логов из https://api.github.com/meta (domains.actions_inbound)
_LOG_HOST = re.compile(r"productionresultssa\d{1,4}\.blob\.core\.windows\.net"
                       r"|(?:[a-z0-9-]+\.)+actions\.githubusercontent\.com")

_STATUS_TEXT = {
    401: "GitHub refused the token (expired or revoked).",
    403: "GitHub forbade this: the token lacks '{permission}' or a repository rule blocks it.",
    404: f"Not found in {OWNER}, or the token cannot see it (needs '{{permission}}').",
    405: "GitHub does not allow this now (for example, the pull request is not mergeable).",
    409: "GitHub reports a conflict (head moved or file changed); read again before retrying.",
    410: "GitHub no longer keeps this (expired log or disabled issues).",
    422: "GitHub rejected the arguments.",
}


class GithubFailure(Exception):
    """GitHub отказал или не ответил. `payload` — готовый для агента ответ без служебных данных."""

    def __init__(self, error: str, status: int | None = None, **details: Any) -> None:
        super().__init__(error)
        self.status = status
        self.payload = {"error": error, **({"status": status} if status else {}), **details}

    def answer(self, permission: str) -> dict[str, Any]:
        """Ответ агенту: в тексте названо право токена, которого требует инструмент."""
        return {**self.payload, "error": self.payload["error"].replace("{permission}", permission)}


def failure_of(reply: httpx.Response) -> GithubFailure:
    status = reply.status_code
    if 300 <= status < 400:
        return GithubFailure("GitHub redirected (repository renamed or moved); "
                             "use the current name.", status)
    if status in (403, 429) and (reply.headers.get("x-ratelimit-remaining") == "0"
                                 or "retry-after" in reply.headers):
        return GithubFailure("GitHub rate limit reached; retry later.", status)
    details: dict[str, Any] = {}
    try:
        body = reply.json()
    except ValueError:
        body = None
    if isinstance(body, dict) and isinstance(body.get("message"), str):
        details["github_message"] = body["message"][:300]
    if isinstance(body, dict) and isinstance(body.get("errors"), list):
        found = [e.get("message") or e.get("code") if isinstance(e, dict) else e
                 for e in body["errors"][:5]]
        if problems := [str(x)[:200] for x in found if x]:
            details["problems"] = problems
    return GithubFailure(_STATUS_TEXT.get(status, "GitHub returned an error."), status, **details)


def log_url(location: str) -> httpx.URL | None:
    """Адрес лога, если это хранилище GitHub Actions по https; иначе None."""
    try:
        url = httpx.URL(location)
    except httpx.InvalidURL:
        return None
    good = (url.scheme == "https" and url.port in (None, 443) and not url.userinfo
            and _LOG_HOST.fullmatch(url.host.lower()))
    return url if good else None


class GithubApi:
    """Клиент одного вызова инструмента: `async with GithubApi(token) as api`."""

    def __init__(self, token: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport
        self._client = httpx.AsyncClient(
            base_url=API, transport=transport, trust_env=False, follow_redirects=False,
            timeout=TIMEOUT, headers={"Authorization": f"Bearer {token}",
                                      "X-GitHub-Api-Version": "2022-11-28",
                                      "User-Agent": "vera-hub"})

    async def __aenter__(self) -> GithubApi:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self._client.aclose()

    async def _raw(self, req: Request) -> httpx.Response:
        try:
            return await self._client.request(req.method, req.path, params=req.query,
                                              json=req.body, headers={"Accept": req.accept})
        except httpx.HTTPError:
            text = "GitHub did not answer."
            if req.method != "GET":
                text += " The change may have been applied: read the state before retrying."
            raise GithubFailure(text) from None

    async def send(self, req: Request) -> httpx.Response:
        reply = await self._raw(req)
        if not 200 <= reply.status_code < 300:
            raise failure_of(reply)
        if len(reply.content) > MAX_BODY:
            raise GithubFailure("GitHub answer is too large.")
        return reply

    async def json(self, req: Request) -> Any:
        reply = await self.send(req)
        try:
            return reply.json() if reply.content else {}
        except ValueError:
            raise GithubFailure("GitHub answer is not JSON.") from None

    async def pages(self, path: str, key: str, query: dict[str, Any]) -> list[dict[str, Any]]:
        """Весь список целиком. Не поместился в MAX_PAGES — ошибка, а не молчаливый обрез."""
        out: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            data = await self.json(Request("GET", path, {**query, "per_page": 100, "page": page}))
            rows = data.get(key) if isinstance(data, dict) else None
            if not isinstance(rows, list):
                raise GithubFailure(BAD_SHAPE)
            out.extend(r for r in rows if isinstance(r, dict))
            if len(rows) < 100:
                return out
        raise GithubFailure(f"GitHub lists more than {MAX_PAGES * 100} items; cannot read them all.")

    async def log_tail(self, path: str, limit: int) -> dict[str, Any]:
        """Последние `limit` байт лога; `truncated` — начало отрезано."""
        reply = await self._raw(Request("GET", path))
        if reply.status_code not in (302, 307):
            raise failure_of(reply)
        url = log_url(reply.headers.get("location", ""))
        if url is None:
            raise GithubFailure("GitHub pointed to an unknown log storage; the log was not read.")
        tail, total = b"", 0
        try:
            async with (httpx.AsyncClient(transport=self._transport, trust_env=False,
                                          follow_redirects=False, timeout=TIMEOUT) as storage,
                        storage.stream("GET", url) as got):
                if got.status_code != 200:
                    raise GithubFailure("GitHub log storage refused the log.", got.status_code)
                async for chunk in got.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_LOG:
                        raise GithubFailure("The log is too large to read.")
                    tail = (tail + chunk)[-limit:]
        except httpx.HTTPError:
            raise GithubFailure("GitHub log storage did not answer.") from None
        return {"log": tail.decode("utf-8", "replace"), "truncated": total > limit,
                "total_bytes": total}
