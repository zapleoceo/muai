"""Official Threads HTTP behavior against an ASGI replacement server."""
from __future__ import annotations

import logging
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from threads_kit import ThreadsServer
from vera_shared.threads.api import (
    APP_ID,
    CALLBACK,
    SCOPES,
    ThreadsAPI,
    ThreadsError,
    authorize_url,
)
from vera_shared.threads.publish import finish, publish

pytestmark = pytest.mark.asyncio


async def test_authorize_all_permissions_and_exact_callback():
    query = parse_qs(urlsplit(authorize_url("state-value")).query)
    assert query == {"client_id": [APP_ID], "redirect_uri": [CALLBACK], "response_type": ["code"],
                     "state": ["state-value"], "scope": [",".join(SCOPES)]}
    assert len(SCOPES) == 11


async def test_exchange_refresh_and_no_secret_logs(caplog):
    server = ThreadsServer()
    caplog.set_level(logging.INFO, logger="httpx")
    async with server.client() as http:
        api = ThreadsAPI(http)
        grant = await api.exchange("code-value", "app-secret-value")
        assert grant == {"access_token": "long-token", "expires_in": 5184000, "user_id": "42"}
        assert (await api.refresh("long-token", "42"))["access_token"] == "renewed-token"
    short, long, app, debug, refresh = server.calls
    assert short[2] == {"client_id": APP_ID, "client_secret": "app-secret-value", "code": "code-value",
                         "grant_type": "authorization_code", "redirect_uri": CALLBACK}
    assert long[2]["grant_type"] == "th_exchange_token"
    assert long[2]["access_token"] == "short-token"
    assert app[2]["grant_type"] == "client_credentials"
    assert debug[2] == {"input_token": "long-token", "access_token": "app-token"}
    assert refresh[2] == {"access_token": "long-token", "grant_type": "th_refresh_token"}
    assert all(value not in caplog.text for value in ("app-secret-value", "short-token", "long-token"))


@pytest.mark.parametrize(("operation", "args", "method", "path"), [
    ("profile", {}, "GET", "/v1.0/me"),
    ("posts", {"limit": 3, "after": "cursor"}, "GET", "/v1.0/me/threads"),
    ("replies", {"post_id": "7"}, "GET", "/v1.0/7/replies"),
    ("manage_reply", {"post_id": "7", "hide": True}, "POST", "/v1.0/7/manage_reply"),
    ("manage_reply", {"post_id": "7", "hide": False}, "POST", "/v1.0/7/manage_reply"),
    ("mentions", {}, "GET", "/v1.0/me/mentions"),
    ("insights", {"post_id": "7"}, "GET", "/v1.0/7/insights"),
    ("search", {"query": "beer"}, "GET", "/v1.0/keyword_search"),
    ("delete", {"post_id": "7"}, "DELETE", "/v1.0/7"),
])
async def test_http_operations(operation, args, method, path):
    server = ThreadsServer()
    async with server.client() as http:
        result = await ThreadsAPI(http).call(operation, args, "long-token")
    assert server.calls[0][:2] == (method, path)
    assert "long-token" not in str(result)
    if operation == "posts":
        assert server.calls[0][2]["limit"] == "3"
        assert result["paging"] == {"cursors": {"after": "next-page"}}
    if operation == "manage_reply":
        assert server.calls[0][2]["hide"] == str(args["hide"]).lower()


@pytest.mark.parametrize("args", [
    {"text": "A text post"},
    {"text": "An image", "images": ["https://example.org/a.jpg"]},
    {"images": ["https://example.org/a.jpg", "https://example.org/b.jpg"]},
    {"text": "A reply", "reply_to_id": "7"},
])
async def test_publish_text_image_carousel_reply(args):
    server = ThreadsServer()
    async with server.client() as http:
        assert await publish(ThreadsAPI(http), "long-token", args) == {"id": "999"}
    creates = [call for call in server.calls if call[:2] == ("POST", "/v1.0/me/threads")]
    expected = "CAROUSEL" if len(args.get("images", [])) > 1 else "IMAGE" if args.get("images") else "TEXT"
    assert creates[-1][2]["media_type"] == expected
    if expected == "CAROUSEL":
        assert len(creates) == 3
        assert all(call[2]["is_carousel_item"] == "true" for call in creates[:2])
        assert len(creates[-1][2]["children"].split(",")) == 2
    if args.get("reply_to_id"):
        assert creates[-1][2]["reply_to_id"] == "7"
    assert server.calls[-1][:2] == ("POST", "/v1.0/me/threads_publish")


async def test_provider_error_is_safe_and_publish_not_retried():
    server = ThreadsServer()
    server.failure = "v1.0/me/threads_publish"
    async with server.client() as http:
        with pytest.raises(ThreadsError) as caught:
            await publish(ThreadsAPI(http), "long-token", {"text": "Post"})
    assert "SECRET-TOKEN" not in str(caught.value)
    assert len([c for c in server.calls if c[1].endswith("threads_publish")]) == 1


@pytest.mark.parametrize("args", [{}, {"images": ["file:///secret"]}, {"text": "reply", "reply_to_id": "../me"}])
async def test_invalid_publish_does_not_call_provider(args):
    server = ThreadsServer()
    async with server.client() as http:
        with pytest.raises(ThreadsError):
            await publish(ThreadsAPI(http), "token", args)
    assert not server.calls


async def test_network_failure_does_not_expose_url():
    def fail(request):
        raise httpx.ConnectError("long-token app-secret-value", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as http:
        with pytest.raises(ThreadsError, match="unavailable") as caught:
            await ThreadsAPI(http).refresh("long-token", "42")
    assert "long-token" not in str(caught.value)


async def test_partial_permission_grant_is_not_accepted():
    server = ThreadsServer()
    server.scopes = ["threads_basic"]
    async with server.client() as http:
        with pytest.raises(ThreadsError, match="all permissions"):
            await ThreadsAPI(http).exchange("code-value", "app-secret-value")


async def test_processing_media_continues_same_container_without_recreating_it():
    server = ThreadsServer()
    server.status = "IN_PROGRESS"
    async with server.client() as http:
        api = ThreadsAPI(http)
        pending = await publish(api, "long-token", {"images": ["https://example.org/a.jpg"]})
        assert pending["status"] == "IN_PROGRESS"
        assert not any(c[1].endswith("threads_publish") for c in server.calls)
        server.status = "FINISHED"
        assert await finish(api, "long-token", pending["container_id"]) == {"id": "999"}
    assert len([c for c in server.calls if c[:2] == ("POST", "/v1.0/me/threads")]) == 1
    assert server.calls[-1][2]["creation_id"] == pending["container_id"]


async def test_already_published_container_is_not_published_twice():
    server = ThreadsServer()
    server.status = "PUBLISHED"
    async with server.client() as http:
        result = await finish(ThreadsAPI(http), "long-token", "100")
    assert result["status"] == "PUBLISHED"
    assert [c[0] for c in server.calls] == ["GET"]
