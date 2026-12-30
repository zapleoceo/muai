"""Threads HTTP contract; provider errors never expose credentials."""
from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import urlencode

import httpx

APP_ID = "1676299007318963"
CALLBACK = "https://my.zapleo.com/console/threads/callback"
BASE = "https://graph.threads.com"
SCOPES = (
    "threads_basic", "threads_content_publish", "threads_delete", "threads_keyword_search",
    "threads_location_tagging", "threads_manage_insights", "threads_manage_mentions",
    "threads_manage_replies", "threads_profile_discovery", "threads_read_replies",
    "threads_share_to_instagram",
)
POST_FIELDS = "id,text,timestamp,permalink,media_type,media_url,children"


class ThreadsError(Exception):
    """Safe provider failure code, without response body or request URL."""


class _HideTokenURLs(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not any(host in record.getMessage() for host in ("graph.threads.net", "graph.threads.com"))


logging.getLogger("httpx").addFilter(_HideTokenURLs())


def authorize_url(state: str) -> str:
    return "https://www.threads.com/oauth/authorize?" + urlencode({
        "client_id": APP_ID, "redirect_uri": CALLBACK, "response_type": "code",
        "scope": ",".join(SCOPES), "state": state,
    })


class ThreadsAPI:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self.http = http

    async def request(self, method: str, path: str, *, token: str = "",
                      **values: Any) -> dict[str, Any]:
        if token:
            values["access_token"] = token
        options = {"params" if method in {"GET", "DELETE"} else "data": values}
        try:
            response = await self.http.request(
                method, BASE + path, timeout=30, **options)
            body = response.json()
        except (httpx.HTTPError, ValueError):
            message = ("Threads publish outcome unknown; inspect own posts before trying again"
                       if path.endswith("/threads_publish") else "Threads unavailable")
            raise ThreadsError(message) from None
        if response.status_code >= 400 or not isinstance(body, dict) or "error" in body:
            raise ThreadsError(f"Threads rejected request ({response.status_code})")
        # Provider paging URLs carry access_token; callers use cursors instead.
        if isinstance(body.get("paging"), dict):
            body["paging"] = {"cursors": body["paging"].get("cursors", {})}
        return body

    async def exchange(self, code: str, secret: str) -> dict[str, Any]:
        short = await self.request("POST", "/oauth/access_token", client_id=APP_ID,
                                   client_secret=secret, code=code,
                                   grant_type="authorization_code", redirect_uri=CALLBACK)
        if not short.get("access_token") or not short.get("user_id"):
            raise ThreadsError("Threads returned no account")
        long = await self.request("GET", "/access_token", grant_type="th_exchange_token",
                                  client_secret=secret, access_token=short["access_token"])
        grant = self.grant(long, str(short["user_id"]))
        app = await self.request("GET", "/oauth/access_token", grant_type="client_credentials",
                                 client_id=APP_ID, client_secret=secret)
        if not isinstance(app.get("access_token"), str) or not app["access_token"]:
            raise ThreadsError("Threads returned no app token")
        debug = await self.request("GET", "/debug_token", token=app["access_token"],
                                   input_token=grant["access_token"])
        info = debug.get("data", {})
        if (not isinstance(info, dict) or info.get("is_valid") is not True or str(info.get("app_id")) != APP_ID
                or not isinstance(info.get("scopes"), list)
                or not set(SCOPES).issubset(info.get("scopes", []))):
            raise ThreadsError("Threads did not grant all permissions; reconnect with all permissions")
        return grant

    @staticmethod
    def grant(body: dict[str, Any], user_id: str) -> dict[str, Any]:
        token, ttl = body.get("access_token"), body.get("expires_in")
        if (not isinstance(token, str) or not token or not isinstance(ttl, int) or ttl <= 0
                or not user_id.isdigit()):
            raise ThreadsError("Threads returned no long-lived token")
        return {"access_token": token, "expires_in": ttl, "user_id": user_id}

    async def refresh(self, token: str, user_id: str) -> dict[str, Any]:
        body = await self.request("GET", "/refresh_access_token",
                                  grant_type="th_refresh_token", access_token=token)
        return self.grant(body, user_id)

    async def call(self, operation: str, args: dict[str, Any], token: str) -> dict[str, Any]:
        ident = str(args.get("post_id", ""))
        if operation in {"replies", "manage_reply", "insights", "delete"} and not ident.isdigit():
            raise ThreadsError("A numeric post_id is required")
        paging = {k: args[k] for k in ("limit", "after", "before") if args.get(k) not in (None, "")}
        if operation == "profile":
            return await self.request("GET", "/v1.0/me", token=token,
                                      fields="id,username,name,threads_profile_picture_url,threads_biography")
        if operation == "posts":
            return await self.request("GET", "/v1.0/me/threads", token=token,
                                      fields=POST_FIELDS, **paging)
        if operation == "replies":
            return await self.request("GET", f"/v1.0/{ident}/replies", token=token,
                                      fields=POST_FIELDS + ",hide_status", **paging)
        if operation == "manage_reply":
            if not isinstance(args.get("hide"), bool):
                raise ThreadsError("hide must be boolean")
            return await self.request("POST", f"/v1.0/{ident}/manage_reply", token=token,
                                      hide=str(args["hide"]).lower())
        if operation == "mentions":
            return await self.request("GET", "/v1.0/me/mentions", token=token,
                                      fields=POST_FIELDS, **paging)
        if operation == "insights":
            return await self.request("GET", f"/v1.0/{ident}/insights", token=token,
                                      metric="views,likes,replies,reposts,quotes,shares")
        if operation == "search":
            if not isinstance(args.get("query"), str) or not args["query"].strip():
                raise ThreadsError("query is required")
            return await self.request("GET", "/v1.0/keyword_search", token=token,
                                      q=args["query"], search_type="RECENT", fields=POST_FIELDS, **paging)
        if operation == "delete":
            return await self.request("DELETE", f"/v1.0/{ident}", token=token)
        raise ThreadsError("Unknown Threads operation")


def safe_result(body: dict[str, Any], token: str) -> dict[str, Any]:
    text = json.dumps(body, ensure_ascii=False)
    return json.loads(text.replace(token, "[redacted]")) if token else body
