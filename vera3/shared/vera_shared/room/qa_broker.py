"""One idempotent QA job per submission. Broker owns the Sonnet -> Sol transition."""
from __future__ import annotations

import json
import os

import httpx

from vera_shared.llm.agent_registry import prepare_payload
from vera_shared.llm.templates_core import TEMPLATES
from vera_shared.redact_view import redact_view
from vera_shared.room import qa

QUEUE = "agent.office.qa"
PROMPT = TEMPLATES["otk"]


def verdict(body):
    route = body.get("route") or {}
    chosen = route.get("chosen") or {}
    provider = chosen.get("provider")
    served = body.get("model_served")
    selected = chosen.get("model")
    if (route.get("queue") != QUEUE or provider not in ("claude-sub", "codex-sub")
            or type(route.get("version")) is not int):
        raise ValueError("unverified model")
    if served is None:
        # Some subscription adapters report the selected route without a served-model field.
        if (not isinstance(selected, str) or not selected.strip() or body.get("model") != selected
                or body.get("provider") != provider):
            raise ValueError("unverified model")
    elif not isinstance(served, str) or not served.strip():
        raise ValueError("unverified model")
    output = json.loads(body["text"])
    if (type(output["approved"]) is not bool or not isinstance(output["reason"], str)
            or not output["reason"].strip()):
        raise ValueError("missing verdict")
    return output["approved"], output["reason"], {"model_served": served, "model_selected": selected,
                                                 "provider": provider, "queue": QUEUE, "version": route["version"]}


def question(rules, facts):
    """The review turn: rules and the change as data. The agent instruction is added by the sender."""
    return {"messages": [{"role": "system", "content": rules},
                         {"role": "user", "content": json.dumps(facts, ensure_ascii=False)}],
            "max_tokens": 1500, "temperature": 0, "response_format": {"type": "json_object"}}


async def policy_for(project):
    from vera_shared.inbox.policy import load_policy
    return await load_policy(project, "otk")


async def check(room, task_id, revision, ci, base, tree, diff, *, verify=None):
    rev, data, goal = await qa.start(room, task_id, revision, ci, base, tree)
    job = data.get("job")
    url = os.environ.get("BROKER_URL", "").rstrip("/")
    key = os.environ.get("BROKER_PROJECT_KEY")
    evidence = {}
    try:
        if not url or not key:
            raise ValueError("missing broker configuration")
        async with httpx.AsyncClient(base_url=url, headers={"X-Project-Key": key}, timeout=12) as client:
            if job:
                response = await client.get(f"/v1/jobs/{job}")
                if response.status_code == 404:
                    raise ValueError("job gone")
            else:
                policy = await policy_for(data["project"])
                if not policy.allowed or not diff.strip() or len(diff) > 60000:
                    raise ValueError("policy missing or incomplete diff")
                evidence = {"policy": policy.receipt}
                ready = await client.get(f"/v1/queues/{QUEUE}/readiness", params={"require_subscription": "true"})
                if ready.raise_for_status().json().get("ready") is not True:
                    raise ValueError("queue unavailable")
                request = {**question(f"{PROMPT}\n{policy.prompt}", {"goal": redact_view(goal), "sha": data["sha"],
                                                      "diff": redact_view(diff)}), "workflow": "office-qa"}
                request = await prepare_payload("otk", request)
                response = await client.post("/v1/jobs", params={"queue": QUEUE}, json=request,
                                             headers={"Idempotency-Key": f"office-qa-{data['submission']}"})
            body = response.raise_for_status().json()
            if (body.get("status") in ("running", "pending", "queued")
                    or (not job and "job_id" in body and not body.get("status"))):
                if job:
                    return {"status": "qa_running", "revision": rev}
                job_id = body["job_id"]
                if type(job_id) is not int or job_id < 1:
                    raise ValueError("invalid job")
                return await qa.remember_job(room, task_id, rev, job_id, policy.receipt)
            if body.get("status") != "done":
                raise ValueError("job failed")
            approved, reason, proof = verdict(body)
            evidence.update(proof)
    except httpx.HTTPError as exc:
        if job and (not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code >= 500
                    or exc.response.status_code == 429):
            # A polling interruption does not prove the reviewer has stopped.
            return {"status": "qa_running", "revision": rev}
        approved, reason = None, "Брокер недоступен"
    except (AttributeError, ValueError, KeyError, TypeError, ImportError):
        approved, reason = None, "нет достоверного результата автоматической проверки"
    if approved is not None and verify is not None and not await verify(data):
        approved, reason = False, "Версия PR изменилась. Сдайте актуальный SHA."
    return await qa.finish(room, task_id, rev, approved, reason, evidence=evidence)
