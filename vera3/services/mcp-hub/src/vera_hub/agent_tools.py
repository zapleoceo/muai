"""Private read-only Hub path for Pult-assigned logical agents."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import time
from collections import Counter
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from vera_shared.hub import agent_access as acl
from vera_shared.hub.agent_tools import (
    MAX_BYTES,
    PATH,
    SEARCH,
    SIGNATURE,
    sign_agent_request,
)
from vera_shared.hub.names import needs_write, split_tool_name
from vera_shared.hub.secrets import hub_key
from vera_shared.redact_view import redact_tree, redact_view

from vera_hub.calls import record_call
from vera_hub.catalog import Catalog, prefixed
from vera_hub.upstreams import Registry, Upstream

_LOCAL = {
    "vera/room": {"room_tasks", "room_task_inventory", "room_task_history", "room_task_changes"},
    "vera/memory": {"search", "recent_events", "get_event", "list_sources", "entity_find",
                    "entity_context", "graph_neighbours", "timeline"},
}
_BLOCK = re.compile(
    r"(?:^|[_-])(?:add|create|update|write|delete|set|put|submit|post|edit|modify|send|upload|"
    r"download|export|auth|secret|token|credentials?|password|execute?|run|eval|shell|script|"
    r"command|cmd|sql|query_sql|request|http|rpc|call|proxy|fetch|url|uri|path|file|webhook|"
    r"prompt|header|cookie|api_key|access_key|action)(?:$|[_-])", re.I)
_READ = re.compile(r"(?:^|[_-])(?:search|read|get|list|find|lookup|show|status|count|browse|"
                   r"guide|inventory|overview|describe|stats|summary|history)(?:$|[_-])", re.I)
_ERROR = {"isError": True, "content": []}


def _connector(up: Upstream) -> str:
    return f"{up.project}/{up.slug}"


def _unsafe(value, depth=0) -> bool:
    if depth > 14:
        return True
    if isinstance(value, dict):
        return any(k in {"pattern", "patternProperties", "contentSchema"} or k.startswith("$")
                   or "://" in k or _BLOCK.search(re.sub(r"([a-z])([A-Z])", r"\1_\2", k))
                   or _unsafe(v, depth + 1) for k, v in value.items())
    if isinstance(value, list):
        return any(_unsafe(v, depth + 1) for v in value)
    return isinstance(value, str) and ("://" in value or redact_view(value) != value)


def _inline(schema, defs: dict, budget: list, depth=0):
    """Resolve only finite local definitions. No resolver can access a URL or filesystem."""
    budget[0] -= 1
    if depth > 14 or budget[0] < 0:
        raise ValueError
    if isinstance(schema, dict):
        if "$ref" in schema:
            ref = schema["$ref"]
            if not re.fullmatch(r"#/\$defs/[\w.-]+", ref) or len(schema) != 1:
                raise ValueError
            return _inline(defs[ref[8:]], defs, budget, depth + 1)
        return {k: _inline(v, defs, budget, depth + 1) for k, v in schema.items()}
    if isinstance(schema, list):
        return [_inline(v, defs, budget, depth + 1) for v in schema]
    return schema


def _clean(text: str, secret: str) -> str:
    if secret:
        text = text.replace(secret, "[redacted]")
    try:
        obj = json.loads(text)
    except ValueError:
        return redact_view(text)
    return redact_view(json.dumps(redact_tree(obj), ensure_ascii=False))


def _spec(up: Upstream, tool: dict, secret: str) -> dict | None:
    spec = prefixed(up, tool)
    if not spec or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", spec["name"]):
        return None
    name = tool["name"]
    hint = tool.get("annotations") or {}
    connector = _connector(up)
    if needs_write(up.project, up.slug, name):
        return None  # запись выдаётся только агентам хаба, поимённо
    if hint.get("destructiveHint") is True or hint.get("readOnlyHint") is False:
        return None
    if connector in _LOCAL and up.transport == "http" and up.auth_kind == "bearer" and up.url.rstrip("/") == "http://mcp:8000/mcp":
        if name not in _LOCAL[connector]:
            return None
    elif hint.get("readOnlyHint") is not True or not _READ.search(name) or _BLOCK.search(name):
        return None
    if connector == "sniffer/owner" and name not in {"overview", "inventory", "session_status"}:
        return None
    schema = dict(tool["inputSchema"])
    if schema.get("type") != "object" or len(json.dumps(schema)) > 12000:
        return None
    defs = schema.pop("$defs", {})
    schema = _inline(schema, defs, [384])
    raw = json.dumps(schema, ensure_ascii=False)
    if (len(raw) > 8192 or (secret and (secret in raw or secret in spec["name"]))
            or _unsafe(schema) or redact_tree(schema) != schema):
        return None
    schema["additionalProperties"] = False
    Draft202012Validator.check_schema(schema)
    return {"name": spec["name"], "inputSchema": schema, "annotations": {"readOnlyHint": True},
            "description": _clean(spec["description"], secret)[:300]}


async def _specs(catalog: Catalog, up: Upstream) -> list[dict]:
    await catalog.ensure(up)
    tools = catalog.cached(up) or []
    names = Counter(t.get("name") for t in tools if isinstance(t.get("name"), str))
    secret = up.secret()
    result = []
    for tool in tools:
        try:
            if names[tool["name"]] == 1 and (spec := _spec(up, tool, secret)):
                result.append(spec)
        except Exception:
            continue
    return result


def _output(reply, up: Upstream, *, publisher_search: bool = False) -> dict:
    if reply.get("isError"):
        return _ERROR
    secret = up.secret()
    texts = [_clean(c["text"], secret) for c in reply.get("content", [])
             if c.get("type") == "text" and isinstance(c.get("text"), str)]
    if not texts:
        return _ERROR
    text = "\n".join(texts)
    if publisher_search and len(text) > 6000:
        # Keep the publisher rows and source outages together across the connector text limit.
        try:
            data = json.loads(text)
            data["results"] = [row for row in data["results"]
                               if row.get("provenance") == "official_distribution"]
            text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        except (ValueError, KeyError, TypeError, AttributeError):
            return _ERROR
        if len(text) > 6000:
            return _ERROR
    return {"content": [{"type": "text", "text": text[:6000]}], "isError": False}


async def _execute(reg: Registry, catalog: Catalog, data: dict) -> dict:
    subject = data["subject"]
    grants = await acl.allowed_connectors(subject)
    listing = data["op"] == "list"
    if not grants:
        return {"tools": []} if listing else _ERROR
    ups = [up for up in await reg.upstreams(fresh=True)
           if _connector(up) in grants and not up.blocker()
           and urlsplit(up.url).path.rstrip("/") not in {"/mcp/google-hub", "/mcp/telegram-hub", "/mcp/wiki-hub"}]
    if listing:
        groups = await asyncio.gather(*(_specs(catalog, up) for up in ups), return_exceptions=True)
        current = await acl.allowed_connectors(subject)
        return {"tools": [item for up, group in zip(ups, groups, strict=True)
                          if isinstance(group, list) and _connector(up) in current for item in group][:64]}
    name, args = data["name"], data["arguments"]
    parts = split_tool_name(name)
    if not parts or not isinstance(args, dict) or _unsafe(args) or redact_tree(args) != args:
        return _ERROR
    project, slug, tool = parts
    up = next((u for u in ups if (u.project, u.slug) == (project, slug)), None)
    if not up:
        return _ERROR
    spec = next((s for s in await _specs(catalog, up) if s["name"] == name), None)
    if not spec or not Draft202012Validator(spec["inputSchema"]).is_valid(args):
        return _ERROR
    actor = "ai_" + hashlib.sha256(subject.encode()).hexdigest()[:24]
    started = time.monotonic()
    async def authorized() -> bool:
        return up in await reg.upstreams(fresh=True) and await acl.connector_allowed(subject, _connector(up))

    status = "error"
    try:
        try:
            reply = await reg.call(up, "tools/call", {"name": tool, "arguments": args},
                                   agent=actor, authorize=authorized)
        except PermissionError:
            status = "denied"
            return _ERROR
        if not await authorized():
            status = "denied"
            return _ERROR
        result = _output(reply, up, publisher_search=(
            subject == "persona:staff-torrent-search" and name == "vera__torrent__search_torrents"
        ))
        if not result["isError"]:
            status = "ok"
        return result
    finally:
        record_call(actor, "tools/call", status, int(1000 * (time.monotonic() - started)),
                    project=project, upstream=slug, tool=name)


def agent_route(reg: Registry, catalog: Catalog) -> Route:
    seen: dict[str, int] = {}

    async def endpoint(request: Request) -> Response:
        try:
            if "origin" in request.headers:
                return Response(status_code=403)
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > MAX_BYTES:
                    return Response(status_code=413)
                raw.extend(chunk)
            signature = request.headers.get(SIGNATURE, "").encode()
            search_key = os.getenv("HUB_SEARCH_KEY", "").strip()
            signed = hmac.compare_digest(signature, sign_agent_request(hub_key(), raw).encode())
            if not signed and (len(search_key) < 32 or not hmac.compare_digest(
                    signature, sign_agent_request(search_key, raw).encode())):
                return Response(status_code=403)
            data = json.loads(raw)
            json.dumps(data, allow_nan=False)
            subject, nonce, at = data["subject"], data["nonce"], data["at"]
            now = int(time.time())
            if (not isinstance(subject, str) or (not signed and subject not in SEARCH)
                    or data["op"] not in ("list", "call") or type(at) is not int or abs(now - at) > 30
                    or not re.fullmatch("[0-9a-f]{32}", nonce)):
                return Response(status_code=403)
            for old in [n for n, end in seen.items() if end < now]:
                del seen[old]
            if nonce in seen or len(seen) >= 4096:
                return Response(status_code=403)
            seen[nonce] = at + 30
            return JSONResponse(await _execute(reg, catalog, data), headers={"Cache-Control": "no-store"})
        except Exception:
            return Response(status_code=400)

    return Route(PATH, endpoint, methods=["POST"])
