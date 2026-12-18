"""Owner console to Broker runs of all projects: whitelisted filters, listed fields, CSV relay."""
from __future__ import annotations

import httpx
import pytest
from console_kit import client, console_app
from test_console_broker_keys import broker  # noqa: F401  (fixture)

pytestmark = pytest.mark.asyncio
BASE = "/console/api/studio/broker/runs"
RUN = {"ref": "job-12", "request_id": "job-12", "created_at": "2026-12-18T10:00:00Z", "is_job": True,
       "is_agent": False, "state": "failed", "tries": 1, "project_id": 1, "project": "stepan",
       "workflow": None, "capability": "chat:deep", "provider": "groq", "model": "m", "model_served": None,
       "key_label": "k2", "tokens_in": 1, "tokens_out": 2, "cache_read_tokens": 0, "cache_write_tokens": 0,
       "cost_usd": 0.0, "billing": None, "wait_ms": 5, "latency_ms": 10, "job_retries": 0,
       "job_error": "all providers failed", "labels": {}, "http_status": 500, "error_kind": "X",
       "error_label": "Ошибка провайдера"}


async def test_list_passes_only_known_filters(sqlite_db, broker):  # noqa: F811
    async with client(console_app()) as owner:
        broker["reply"] = httpx.Response(200, json={"runs": [{**RUN, "payload": "secret"}], "page": 0,
                                                    "page_size": 50, "has_more": False})
        res = await owner.get(BASE, params={"status": "failed", "project": "1", "evil": "x", "q": "j" * 99})
        assert res.json()["runs"] == [RUN] and "secret" not in res.text
        sent = broker["seen"][-1].url.params
        assert sent["status"] == "failed" and "evil" not in sent and len(sent["q"]) == 64
        broker["reply"] = httpx.Response(403)
        res = await owner.get(BASE)
        assert res.status_code == 503 and "runs:read" in res.json()["detail"]


async def test_card_and_csv(sqlite_db, broker):  # noqa: F811
    async with client(console_app()) as owner:
        broker["reply"] = httpx.Response(200, json={"summary": RUN, "job": None, "attempts": []})
        assert (await owner.get(BASE + "/job-12")).json()["summary"]["ref"] == "job-12"
        assert (await owner.get(BASE + "/x-1")).status_code == 422
        broker["reply"] = httpx.Response(404)
        assert (await owner.get(BASE + "/9")).status_code == 404
        broker["reply"] = httpx.Response(200, text="request_id\nrq-1\n", headers={"content-type": "text/csv"})
        res = await owner.get(BASE + ".csv", params={"range": "all"})
        assert res.text == "request_id\nrq-1\n" and "attachment" in res.headers["content-disposition"]
        assert broker["seen"][-1].url.path == "/management/runs.csv"
        broker["reply"] = httpx.Response(403, text="private")
        res = await owner.get(BASE + ".csv")
        assert res.status_code == 503 and "private" not in res.text
