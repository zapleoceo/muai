"""HTTP-клиент порта BrokerJobs поверх `/v1/agent/runs` AIbroker (profile=agent-executor).

Ключ — отдельный проект брокера только со scope `llm:agent` и разрешённым профилем
(`OFFICE_BROKER_EXECUTOR_KEY`), не общий ключ Веры (`BROKER_PROJECT_KEY`). Ни ключ, ни
текст ответа брокера в журнал и в отказ не попадают: отказ — только код."""
from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from typing import Any

import httpx

from vera_shared.llm.agent_registry import get_agent
from vera_shared.office.executors.broker_port import (
    PROFILE,
    BrokerCapacity,
    BrokerEvent,
    BrokerEvents,
    BrokerRefused,
    BrokerRunRequest,
    RefusalCode,
    WorkspaceCheck,
)

log = logging.getLogger(__name__)

URL_ENV = "OFFICE_BROKER_URL"
KEY_ENV = "OFFICE_BROKER_EXECUTOR_KEY"
TIMEOUT_S = 20.0
#: брокер обновляет каталог из GitHub; nonce Office живёт 60 секунд
CHECK_TIMEOUT_S = 50.0
#: неверный Retry-After не должен выключать проверку доступа на дни
MAX_RETRY_AFTER_S = 3600
_REFUSALS: dict[int, RefusalCode] = {403: "not_allowed", 409: "busy", 422: "no_repo",
                                     429: "quota", 503: "disabled"}
#: у workspace-check те же коды значат другое: 422 — форма nonce, 503 — воркер недоступен
_CHECK_REFUSALS: dict[int, RefusalCode] = {**_REFUSALS, 422: "bad_request", 502: "git_failed",
                                           503: "unavailable", 504: "timeout"}


def refusal_for(status: int, codes: Mapping[int, RefusalCode] = _REFUSALS) -> RefusalCode:
    return codes.get(status, "unavailable")


def _retry_after(r: httpx.Response) -> int | None:
    raw = r.headers.get("Retry-After", "")
    if not (raw.isascii() and raw.isdigit()):
        return None
    return MAX_RETRY_AFTER_S if len(raw) > 6 else min(int(raw), MAX_RETRY_AFTER_S)


class HttpBrokerJobs:
    def __init__(self, base_url: str | None = None, project_key: str | None = None,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._url = (base_url or os.environ.get(URL_ENV, "")).rstrip("/")
        self._key = project_key or os.environ.get(KEY_ENV, "")
        if not self._url.startswith("https://") and transport is None:
            raise ValueError(f"{URL_ENV} must be an https URL")
        if not self._key:
            raise ValueError(f"{KEY_ENV} is required for broker executors")
        self._transport = transport

    async def _call(self, method: str, path: str, *,
                    codes: Mapping[int, RefusalCode] = _REFUSALS, **kw: Any) -> dict[str, Any]:
        async with httpx.AsyncClient(base_url=self._url, timeout=TIMEOUT_S,
                                     headers={"X-Project-Key": self._key},
                                     transport=self._transport,
                                     follow_redirects=False) as c:
            try:
                r = await c.request(method, path, **kw)
            except httpx.HTTPError as exc:
                log.warning("broker %s %s: %s", method, path, type(exc).__name__)
                raise BrokerRefused("unavailable") from None
        if r.status_code >= 400:
            log.warning("broker %s %s -> %s", method, path, r.status_code)
            raise BrokerRefused(refusal_for(r.status_code, codes), _retry_after(r))
        try:
            data = r.json()
        except ValueError:
            raise BrokerRefused("unavailable") from None
        if not isinstance(data, dict):
            raise BrokerRefused("unavailable")
        return data

    async def capacity(self, capability: str) -> BrokerCapacity:
        d = await self._call("GET", "/v1/agent/executor/capacity",
                             params={"capability": capability})
        return BrokerCapacity(capability=capability, enabled=bool(d.get("enabled")),
                              slots=int(d.get("slots", 0)), in_flight=int(d.get("in_flight", 0)),
                              waiting_quota=int(d.get("waiting_quota", 0)),
                              free=int(d.get("free", 0)),
                              projects=frozenset(str(p) for p in d.get("projects") or ()))

    async def submit(self, req: BrokerRunRequest) -> int:
        body: dict[str, Any] = {
            "capability": req.capability, "prompt": req.prompt, "task_id": req.task_id,
            "account_id": req.account_id, "idempotency_key": req.idempotency_key,
            "wall_timeout_s": req.wall_timeout_s, "idle_timeout_s": req.idle_timeout_s,
            "profile": PROFILE, "project_key": req.project_key}
        if req.model:
            body["model"] = req.model
        if req.publish_message:
            body["publish_message"] = req.publish_message
        entry = await get_agent("office_executor", runtime=True)
        if not req.prompt.strip() or not req.task_id or not req.project_key:
            raise ValueError("Executor requires a project, task and instructions")
        body["prompt"] = (f"{entry['prompt']}\nКонтекст — проект {req.project_key}, карточка {req.task_id}."
                          f"\nЗадание\n{req.prompt}")
        headers = {"X-Agent-Id": entry["id"], "X-Prompt-Version": str(entry["version"])}
        return int((await self._call("POST", "/v1/agent/runs", json=body, headers=headers))["run_id"])

    async def events(self, run_id: int, after_seq: int) -> BrokerEvents:
        d = await self._call("GET", f"/v1/agent/runs/{int(run_id)}/events",
                             params={"after_seq": after_seq})
        items = tuple(BrokerEvent(int(e["seq"]), str(e["type"]), dict(e.get("payload") or {}))
                      for e in d.get("events") or ())
        return BrokerEvents(items, int(d.get("next_after_seq", after_seq)),
                            bool(d.get("finished")))

    async def cancel(self, run_id: int) -> None:
        await self._call("POST", f"/v1/agent/runs/{int(run_id)}/cancel")

    async def workspace_check(self, capability: str, project_key: str,
                              nonce: str) -> WorkspaceCheck:
        d = await self._call("POST", "/v1/agent/executor/workspace-check", json={
            "capability": capability, "project_key": project_key, "nonce": nonce},
            timeout=CHECK_TIMEOUT_S, codes=_CHECK_REFUSALS)
        return WorkspaceCheck(*(str(d.get(k) or "") for k in (
            "project_key", "repo", "branch", "local_head", "remote_head", "nonce")))
