"""HTTP-клиент порта BrokerJobs поверх `/v1/agent/runs` AIbroker (profile=agent-executor).

Ключ — отдельный проект брокера только со scope `llm:agent` и разрешённым профилем
(`OFFICE_BROKER_EXECUTOR_KEY`), не общий ключ Веры (`BROKER_PROJECT_KEY`). Ни ключ, ни
текст ответа брокера в журнал и в отказ не попадают: отказ — только код."""
from __future__ import annotations

import logging
import math
import os
import re
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

import httpx

from vera_shared.llm.agent_registry import get_agent
from vera_shared.office.executors.broker_port import (
    PROFILE,
    BrokerAbsentWindow,
    BrokerAccount,
    BrokerCapacity,
    BrokerEvent,
    BrokerEvents,
    BrokerQuotaWindow,
    BrokerRefused,
    BrokerRunRequest,
    RefusalCode,
    WorkspaceCheck,
)
from vera_shared.office.executors.broker_prompt import run_text
from vera_shared.timeutil import parse_iso_naive

log = logging.getLogger(__name__)

URL_ENV = "OFFICE_BROKER_URL"
KEY_ENV = "OFFICE_BROKER_EXECUTOR_KEY"
TIMEOUT_S = 20.0
#: 409 занятого каталога: свой прогон с тем же ключом брокер вернул бы раньше этой проверки
#: ответы, которые брокер даёт, только когда прогона с этим ключом нет: ключ он сверяет раньше
NOT_CREATED = ((409, "project_workspace_busy"), (400, "session_id"))
KEY_CONFLICT = "idempotency_key already used with a different payload"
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


#: как account в OFFICE_BROKER_EXECUTORS: короткое имя, не email и не ключ
_ACCOUNT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
#: account_fingerprint брокера: HMAC, короткий hex
_FINGERPRINT_RE = re.compile(r"[0-9a-f]{16,64}")
_PLAN_MAX = 64
QUOTA_WINDOWS = ("5h", "week")
QUOTA_UNKNOWN = ("login_unconfirmed", "not_measured", "provider_no_data")


def _iso_utc(raw: Any) -> str | None:
    """ISO-время с поясом → ISO в UTC; без пояса или не время — None."""
    if not isinstance(raw, str) or not raw or len(raw) > 64:
        return None
    try:
        at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at.astimezone(UTC).isoformat() if at.utcoffset() is not None else None


def _event_at(raw: Any) -> datetime | None:
    """`ts` события: брокер шлёт UTC без пояса. Не время — None."""
    if not isinstance(raw, str) or len(raw) > 64:
        return None
    try:
        return parse_iso_naive(raw)
    except ValueError:
        return None


def _quota_window(raw: Any) -> BrokerQuotaWindow | None:
    if not isinstance(raw, dict) or raw.get("window") not in QUOTA_WINDOWS:
        return None
    used = raw.get("percent_used")
    if isinstance(used, bool) or not isinstance(used, int | float) or not math.isfinite(used) \
            or used < 0:
        return None
    resets, measured = _iso_utc(raw.get("resets_at")), _iso_utc(raw.get("measured_at"))
    if resets is None or measured is None:
        return None
    return BrokerQuotaWindow(raw["window"], float(used), resets, measured)


def _absent_window(raw: Any) -> BrokerAbsentWindow | None:
    """{window, not_applicable: true, measured_at}: только точное true и время подтверждения."""
    if (not isinstance(raw, dict) or raw.get("window") not in QUOTA_WINDOWS
            or raw.get("not_applicable") is not True):
        return None
    measured = _iso_utc(raw.get("measured_at"))
    return BrokerAbsentWindow(raw["window"], measured) if measured is not None else None


def parse_account(raw: Any) -> BrokerAccount | None:
    """Поле account из capacity. Нет поля, null, не объект или неверный account_id — None.
    Неверный plan — plan=None; неверное окно отбрасывается, остальные остаются."""
    if not isinstance(raw, dict):
        return None
    account_id = raw.get("account_id")
    if not isinstance(account_id, str) or not _ACCOUNT_ID_RE.fullmatch(account_id):
        return None
    plan = raw.get("plan")
    if not (isinstance(plan, str) and 0 < len(plan.strip()) <= _PLAN_MAX and plan.isprintable()):
        plan = None
    windows = raw.get("quota_windows")
    parsed = [w for w in (_quota_window(x) for x in windows) if w is not None] \
        if isinstance(windows, list) else []
    latest: dict[str, BrokerQuotaWindow] = {}
    for w in parsed:  # повтор окна — берётся самый свежий замер
        old = latest.get(w.window)
        if old is None or (datetime.fromisoformat(w.measured_at)
                           > datetime.fromisoformat(old.measured_at)):
            latest[w.window] = w
    absent: dict[str, BrokerAbsentWindow] = {}
    for a in filter(None, map(_absent_window, windows if isinstance(windows, list) else [])):
        seen = absent.get(a.window)
        if seen is None or (datetime.fromisoformat(a.measured_at)
                            > datetime.fromisoformat(seen.measured_at)):
            absent[a.window] = a
    reason, mark = raw.get("quota_unknown"), raw.get("account_fingerprint")
    if not isinstance(mark, str) or not _FINGERPRINT_RE.fullmatch(mark):
        mark = None
    return BrokerAccount(account_id, plan.strip() if plan else None,
                         tuple(latest[k] for k in QUOTA_WINDOWS if k in latest),
                         reason if not latest and reason in QUOTA_UNKNOWN else None,
                         tuple(absent[k] for k in QUOTA_WINDOWS if k in absent),
                         mark)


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
            conflict = False
            if method == "POST" and path == "/v1/agent/runs" and r.status_code == 409:
                with suppress(ValueError):
                    conflict = r.json() == {"detail": KEY_CONFLICT}
            raise BrokerRefused(refusal_for(r.status_code, codes), _retry_after(r),
                                key_conflict=conflict,
                                no_run=any(r.status_code == status and sign in r.text
                                           for status, sign in NOT_CREATED))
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
                              projects=frozenset(str(p) for p in d.get("projects") or ()),
                              account=parse_account(d.get("account")),
                              opencode_developer_ready=d.get("opencode_developer_ready") is True)

    async def models(self) -> tuple[str, ...]:
        """Подписочные модели для нового выбора, с провайдером: `codex-sub/gpt-6.2-astra`. Без тех,
        что аккаунт сейчас не предлагает (`offered: false`); нет поля или null — берём."""
        rows = (await self._call("GET", "/v1/models")).get("data")
        if not isinstance(rows, list):
            raise BrokerRefused("unavailable")
        return tuple(str(m["id"]) for m in rows if isinstance(m, dict) and "id" in m
                     and m.get("billing_type") == "subscription" and m.get("available") is True
                     and m.get("offered") is not False)

    async def submit(self, req: BrokerRunRequest) -> int:
        body: dict[str, Any] = {
            "capability": req.capability, "prompt": req.prompt, "task_id": req.task_id,
            "account_id": req.account_id, "idempotency_key": req.idempotency_key,
            "wall_timeout_s": req.wall_timeout_s, "idle_timeout_s": req.idle_timeout_s,
            "profile": PROFILE, "project_key": req.project_key}
        if req.capability == "agent:opencode":
            from vera_shared.office.executors.broker_config import KIMI_ACCOUNT, KIMI_MODEL
            if req.model != KIMI_MODEL or req.account_id != KIMI_ACCOUNT:
                raise ValueError("Kimi developer model/account must be pinned")
            body["model"] = f"opencode-go/{KIMI_MODEL}"
        elif req.model:
            body["model"] = req.model
        if req.publish_message:
            body["publish_message"] = req.publish_message
        if req.base_branch and req.base_sha:
            body |= {"base_branch": req.base_branch, "base_sha": req.base_sha}
        if req.session_id and req.capability != "agent:opencode":
            body["session_id"] = req.session_id
        if req.effort and req.capability != "agent:opencode":
            body["effort"] = req.effort
        entry = await get_agent("office_executor", runtime=True)
        if not req.prompt.strip() or not req.task_id or not req.project_key:
            raise ValueError("Executor requires a project, task and instructions")
        body["prompt"] = run_text(entry["prompt"], req.project_key, req.task_id, req.prompt)
        headers = {"X-Agent-Id": entry["id"], "X-Prompt-Version": str(entry["version"])}
        return int((await self._call("POST", "/v1/agent/runs", json=body, headers=headers))["run_id"])

    async def events(self, run_id: int, after_seq: int) -> BrokerEvents:
        d = await self._call("GET", f"/v1/agent/runs/{int(run_id)}/events",
                             params={"after_seq": after_seq})
        items = tuple(BrokerEvent(int(e["seq"]), str(e["type"]), dict(e.get("payload") or {}),
                                  _event_at(e.get("ts")))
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
