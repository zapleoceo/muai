"""MCP-коннектор GitHub `vera/github` для агентов хаба (Duet, DOT), организация `zapleoceo`.

Хаб запускает его stdio-процессом: `python -m vera_hub.github_mcp`. Токен GitHub (fine-grained
token владельца или токен GitHub App) приходит переменной `GITHUB_TOKEN` — это секрет апстрима
(`auth_kind=env`), он хранится только зашифрованным в `hub_upstreams` и в ответы не попадает.
Адрес API зашит (`https://api.github.com`), редиректы не выполняются.

Инструменты: чтение (репозитории, файлы, ветки, коммиты, PR, diff, комментарии, CI) и запись
(ветка, коммит файла, PR, комментарий, review, merge, создание репозитория). Удаление
репозитория есть, но выполняется только для репозитория, который владелец разрешил по имени
флагом `--allow-delete <repo>` в команде апстрима (меняется только в админке хаба), и только с
`confirm` = `zapleoceo/<repo>`. Без флага инструмент отвечает отказом и в GitHub не ходит.

Ответы GitHub проходят через белые списки полей: адреса почты, токены и служебные ссылки API
наружу не уходят, строки и списки урезаны. Текст ошибок свой, из ответа GitHub берётся только
короткое поле `message`.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import json
import os
import re
import sys
from typing import Any

import httpx

from vera_hub.github_tools import ALL_TOOLS, DIFF, ORG, Tool, ToolInputError, repo_name

API = "https://api.github.com"
TOKEN_ENV = "GITHUB_TOKEN"
DELETE_FLAG = "--allow-delete"
PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "vera-github", "version": "1.0"}
MAX_BODY = 10_000_000
MAX_TEXT = 200_000
_TOKEN = re.compile(r"[A-Za-z0-9_]{20,255}")
_LONG = {"body", "patch", "commit.message", "message", "description"}

_STATUS_TEXT = {
    401: "GitHub refused the token (not set, expired or revoked).",
    403: "GitHub forbade this: the token lacks '{permission}' or an org rule blocks it.",
    404: f"Not found in {ORG}, or the token cannot see it.",
    405: "GitHub does not allow this now (for example, the pull request is not mergeable).",
    409: "GitHub reports a conflict (head moved or file changed); read again before retrying.",
    422: "GitHub rejected the arguments.",
}

REPO_F = ("name", "full_name", "private", "visibility", "archived", "default_branch",
          "description", "html_url", "pushed_at", "updated_at", "language")
ENTRY_F = ("name", "path", "type", "size", "sha")
BRANCH_F = ("name", "commit.sha", "protected")
COMMIT_F = ("sha", "commit.message", "commit.author.name", "commit.author.date", "author.login",
            "html_url")
PR_F = ("number", "title", "state", "draft", "merged", "mergeable", "mergeable_state",
        "user.login", "head.ref", "head.sha", "base.ref", "html_url", "created_at", "updated_at",
        "merged_at", "additions", "deletions", "changed_files", "body")
PR_FILE_F = ("filename", "status", "additions", "deletions", "changes", "patch")
COMMENT_F = ("id", "user.login", "body", "created_at", "html_url")
RUN_F = ("id", "name", "head_branch", "head_sha", "event", "status", "conclusion", "run_attempt",
         "created_at", "html_url")
JOB_F = ("id", "name", "status", "conclusion", "started_at", "completed_at", "html_url")
STEP_F = ("number", "name", "status", "conclusion")


def pick(obj: Any, fields: tuple[str, ...]) -> dict[str, Any]:
    """Только перечисленные скалярные поля (`a.b` → ключ `a_b`), строки урезаны."""
    out: dict[str, Any] = {}
    if not isinstance(obj, dict):
        return out
    for name in fields:
        cur: Any = obj
        for part in name.split("."):
            cur = cur.get(part) if isinstance(cur, dict) else None
        if isinstance(cur, str):
            cur = cur[:4000 if name in _LONG else 300]
        if isinstance(cur, (str, int, float, bool)):
            out[name.replace(".", "_")] = cur
    return out


def _items(data: Any, fields: tuple[str, ...]) -> dict[str, Any] | None:
    if not isinstance(data, list):
        return None
    return {"items": [pick(x, fields) for x in data[:100]]}


def _file(data: Any) -> dict[str, Any] | None:
    if isinstance(data, list):
        return {"text": None, "note": "this path is a folder; use tree_list"}
    if not isinstance(data, dict):
        return None
    if data.get("type") != "file":
        return {**pick(data, ENTRY_F), "text": None, "note": "not a file; use tree_list"}
    out = pick(data, ENTRY_F)
    raw = data.get("content")
    if data.get("encoding") != "base64" or not isinstance(raw, str):
        return {**out, "text": None, "note": "file is too large for the contents API"}
    try:
        text = base64.b64decode(raw).decode("utf-8")
    except (binascii.Error, ValueError):
        return {**out, "text": None, "note": "binary file"}
    return {**out, "text": text[:MAX_TEXT], "truncated": len(text) > MAX_TEXT}


def _view(kind: str, data: Any, reply: httpx.Response) -> dict[str, Any] | None:
    if kind == "diff":
        text = reply.text
        return {"diff": text[:MAX_TEXT], "truncated": len(text) > MAX_TEXT}
    if kind in ("repo", "pr", "comment"):
        fields = {"repo": REPO_F, "pr": PR_F, "comment": COMMENT_F}[kind]
        return pick(data, fields) if isinstance(data, dict) else None
    lists = {"repos": REPO_F, "branches": BRANCH_F, "commits": COMMIT_F, "prs": PR_F,
             "pr_files": PR_FILE_F, "comments": COMMENT_F}
    if kind in lists:
        return _items(data, lists[kind])
    if kind == "contents":
        return _items(data, ENTRY_F) if isinstance(data, list) else _items([data], ENTRY_F)
    if kind == "file":
        return _file(data)
    if not isinstance(data, dict):
        return None
    if kind == "runs":
        runs = _items(data.get("workflow_runs"), RUN_F)
        return runs and {"total": data.get("total_count"), **runs}
    if kind == "jobs":
        jobs = data.get("jobs")
        if not isinstance(jobs, list):
            return None
        return {"items": [{**pick(j, JOB_F), "steps": [pick(s, STEP_F) for s in
                           (j.get("steps") or [])[:100] if isinstance(s, dict)]}
                          for j in jobs[:100] if isinstance(j, dict)]}
    if kind == "ref":
        return pick(data, ("ref", "object.sha"))
    if kind == "commit":
        return pick(data, ("content.path", "content.sha", "commit.sha", "commit.html_url"))
    if kind == "review":
        return pick(data, ("id", "state", "user.login", "html_url", "submitted_at"))
    if kind == "merge":
        return pick(data, ("merged", "sha", "message"))
    return None


class GithubConnector:
    """MCP-сервер коннектора без транспорта: `handle(msg)` → ответ или None."""

    def __init__(self, token: str, *, deletable: tuple[str, ...] | frozenset[str] = (),
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._token = token if _TOKEN.fullmatch(token or "") else ""
        self._deletable = {name.lower() for name in deletable}
        self.tools = {t.name: t for t in ALL_TOOLS}
        self._transport = transport

    def __repr__(self) -> str:
        return (f"GithubConnector(tools={len(self.tools)}, deletable={len(self._deletable)}, "
                f"token={'set' if self._token else 'missing'})")

    def _result(self, data: Any, error: bool = False) -> dict[str, Any]:
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        if self._token and self._token in text:
            # Токен в ответе GitHub не встречается; это страховка, а не путь кода.
            return self._result({"error": "GitHub answer withheld."}, error=True)
        result: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": error}
        if isinstance(data, dict) and not error:
            result["structuredContent"] = data
        return result

    def _failure(self, tool: Tool, reply: httpx.Response) -> dict[str, Any]:
        status = reply.status_code
        if 300 <= status < 400:
            return self._result({"error": "GitHub redirected (repository renamed or moved); "
                                          "use the current name.", "status": status}, error=True)
        if status in (403, 429) and reply.headers.get("x-ratelimit-remaining") == "0":
            return self._result({"error": "GitHub rate limit reached; retry later.",
                                 "status": status}, error=True)
        text = _STATUS_TEXT.get(status, "GitHub returned an error.")
        out: dict[str, Any] = {"error": text.format(permission=tool.permission), "status": status}
        try:
            body = reply.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and isinstance(body.get("message"), str):
            out["github_message"] = body["message"][:300]
        if isinstance(body, dict) and isinstance(body.get("errors"), list):
            found = [e.get("message") or e.get("code") for e in body["errors"][:5]
                     if isinstance(e, dict)]
            if found := [str(x)[:200] for x in found if x]:
                out["problems"] = found
        return self._result(out, error=True)

    async def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        tool = self.tools.get(name)
        if tool is None:
            return self._result({"error": f"unknown tool {name}"}, error=True)
        try:
            req = tool.request(args)
            repo = repo_name(args) if tool.destructive else ""
        except ToolInputError as exc:
            return self._result({"error": str(exc)}, error=True)
        if tool.destructive and repo.lower() not in self._deletable:
            return self._result({
                "error": f"The owner has not approved deleting {ORG}/{repo}. Ask the owner; after "
                         f"their explicit yes for this repository they add '{DELETE_FLAG} {repo}' "
                         "to the connector command in the hub admin."}, error=True)
        if not self._token:
            return self._result({"error": f"{TOKEN_ENV} is not set for the hub upstream"},
                                error=True)
        headers = {"Authorization": f"Bearer {self._token}", "Accept": req.accept,
                   "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "vera-hub"}
        try:
            async with httpx.AsyncClient(
                    base_url=API, transport=self._transport, trust_env=False,
                    follow_redirects=False, timeout=httpx.Timeout(25, connect=5),
                    headers=headers) as client:
                reply = await client.request(req.method, req.path, params=req.query,
                                             json=req.body)
        except httpx.HTTPError:
            return self._result({"error": "GitHub did not answer."}, error=True)
        if not 200 <= reply.status_code < 300:
            return self._failure(tool, reply)
        if len(reply.content) > MAX_BODY:
            return self._result({"error": "GitHub answer is too large."}, error=True)
        if tool.destructive:
            self._deletable.discard(repo.lower())  # одно «да» — одно удаление
            return self._result({"deleted": f"{ORG}/{repo}"})
        data: Any = None
        if req.accept != DIFF:
            try:
                data = reply.json() if reply.content else {}
            except ValueError:
                return self._result({"error": "GitHub answer is not JSON."}, error=True)
        view = _view(tool.view, data, reply)
        if view is None:
            return self._result({"error": "GitHub answer has an unexpected shape."}, error=True)
        return self._result(view)

    async def handle(self, msg: Any) -> dict[str, Any] | None:
        if not isinstance(msg, dict) or "id" not in msg:
            return None  # уведомления ответа не ждут
        rid, method = msg["id"], msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "initialize":
            result: dict[str, Any] = {"protocolVersion": PROTOCOL_VERSION,
                                      "capabilities": {"tools": {"listChanged": False}},
                                      "serverInfo": SERVER_INFO}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [t.spec() for t in self.tools.values()]}
        elif method == "tools/call" and isinstance(params.get("name"), str):
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                return _rpc_error(rid, -32602, "arguments must be an object")
            result = await self.call(params["name"], args)
        else:
            return _rpc_error(rid, -32601, "method not found")
        return {"jsonrpc": "2.0", "id": rid, "result": result}


def _rpc_error(rid: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


async def serve(connector: GithubConnector) -> None:
    """stdio: одна строка — одно сообщение JSON-RPC; вызовы идут параллельно."""
    lock, pending = asyncio.Lock(), set()

    async def answer(msg: Any) -> None:
        reply = await connector.handle(msg)
        if reply is not None:
            async with lock:
                sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
                sys.stdout.flush()

    while line := await asyncio.to_thread(sys.stdin.readline):
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        task = asyncio.create_task(answer(msg))
        pending.add(task)
        task.add_done_callback(pending.discard)
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="vera_hub.github_mcp")
    parser.add_argument(DELETE_FLAG, dest="deletable", action="append", default=[],
                        metavar="REPO", help="repository the owner approved for deletion")
    args = parser.parse_args(argv)
    names = []
    for raw in args.deletable:
        try:
            names.append(repo_name({"repo": raw}))
        except ToolInputError:
            parser.error(f"{DELETE_FLAG}: bad repository name")
    asyncio.run(serve(GithubConnector(os.environ.get(TOKEN_ENV, ""), deletable=tuple(names))))


if __name__ == "__main__":
    main()
