"""Owner console to Broker subscription sign-ins, holds and audit. The sign-in code is never echoed."""
from __future__ import annotations

import json

import httpx
import pytest
from console_kit import client, console_app
from test_console_broker_keys import broker  # noqa: F401  (fixture)

pytestmark = pytest.mark.asyncio
BASE = "/console/api/studio/broker"
CODE = "http://127.0.0.1:1455/auth/callback?code=secret-code-123"
SESSION = {"id": 5, "state": "awaiting_user", "message": None, "active": True, "wants_code": True,
           "verify_url": "https://auth.openai.com/authorize?x=1", "updated_at": "2026-12-18T10:00:00Z"}
ACCOUNT = {"provider": "codex-sub", "account_id": "owner", "name": "GPT_ZAPO", "app": "Codex", "email": None,
           "plan": None, "state": "logged_out", "reason": "not logged in", "checked_at": None, "session": SESSION}


async def test_sign_in_relays_the_code_once(sqlite_db, broker):  # noqa: F811
    async with client(console_app()) as owner:
        broker["reply"] = httpx.Response(200, json=[{**ACCOUNT, "session": {**SESSION, "user_code": "ABCD"}}])
        res = await owner.get(BASE + "/subscriptions")
        assert res.json() == [ACCOUNT] and "ABCD" not in res.text
        broker["reply"] = httpx.Response(200, json=[{**ACCOUNT, "session": {**SESSION, "verify_url": "javascript:x"}}])
        assert (await owner.get(BASE + "/subscriptions")).status_code == 503
        broker["reply"] = httpx.Response(200, json={**SESSION, "state": "code_submitted", "wants_code": False,
                                                    "verify_url": None})
        res = await owner.post(BASE + "/subscriptions/login/5/code", json={"code": CODE})
        assert res.status_code == 200 and "secret-code" not in res.text
        sent = broker["seen"][-1]
        assert sent.url.path == "/management/subscriptions/login/5/code" and json.loads(sent.content) == {"code": CODE}
        broker["reply"] = httpx.Response(409, text="private " + CODE)
        res = await owner.post(BASE + "/subscriptions/login/5/code", json={"code": CODE})
        assert res.status_code == 409 and "secret-code" not in res.text
        assert (await owner.post(BASE + "/subscriptions/codex-sub/../login")).status_code in (404, 422)
        broker["reply"] = httpx.Response(200, json={**SESSION, "state": "requested", "wants_code": False,
                                                    "verify_url": None})
        assert (await owner.post(BASE + "/subscriptions/codex-sub/owner/login")).json()["state"] == "requested"
        res = await owner.post(BASE + "/subscriptions/login/5/cancel", headers={"origin": "https://other.invalid"})
        assert res.status_code == 403


async def test_holds_and_audit(sqlite_db, broker):  # noqa: F811
    async with client(console_app()) as owner:
        broker["reply"] = httpx.Response(200, json={"age_hours": 72, "total_usd": 0.4, "holds": []})
        assert (await owner.get(BASE + "/holds")).json()["total_usd"] == 0.4
        entry = {"id": 9, "actor": "console:owner", "action": "key.edit", "target": "groq/main",
                 "metadata": {"key_id": 1}, "ip": None, "created_at": "2026-12-18T10:00:00Z"}
        broker["reply"] = httpx.Response(200, json={"entries": [entry], "next_before": 9})
        res = await owner.get(BASE + "/audit", params={"action": "key.", "actor": " ", "before": 20})
        assert res.json()["entries"] == [entry]
        assert dict(broker["seen"][-1].url.params) == {"action": "key.", "before": "20"}
        broker["reply"] = httpx.Response(403)
        res = await owner.get(BASE + "/audit")
        assert res.status_code == 503 and "audit:read" in res.json()["detail"]
