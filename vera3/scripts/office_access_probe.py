"""Ответ исполнителя на пробу доступа к проекту (Офис v2, Dot #8939), только stdlib.

Вызывает сам процесс, который будет работать в workspace (для канарейки A — фоновая
команда сессии office_session_wait, для D — прогон брокера), своим токеном и своим handle
экземпляра: office_access_probe → локальные проверки в своём рабочем каталоге своими
учётными данными (workspace_checks) → office_access_result. Ключей и секретов нет;
наружу — только код исхода, без текста ответа сервера.

    outcome = answer_access_probe(call, handle, "ws-acer-vera", "vera")
"""
from __future__ import annotations

import os
import platform
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from room_mcp_client import ToolError
from workspace_checks import CheckResult, check_workspace

DEFAULT_TTL_S = 2700
MAX_TTL_S = 3600
#: Копия `_SAME_ACCESS` из vera_shared: здесь только stdlib, равенство держит тест.
SAME_ACCESS = {"vera": "muai", "vera3": "muai"}
_REFUSAL_RE = re.compile(
    r"\b(access_rejected:[a-z_]+|tools_disabled|stale_instance|hello_required)\b")
Call = Callable[[str, dict[str, Any]], dict[str, Any]]
Checks = Callable[[Path, Path, str], CheckResult]


def error_code(exc: BaseException) -> str:
    if isinstance(exc, ToolError):
        found = _REFUSAL_RE.search(str(exc))
        return found.group(1) if found else "tool_refused"
    return "transport_error"


def probe_registered_workspace(call: Call, instance: str, workspace_id: str, project: str, *,
                               principal: str, session: str, runtime: str, room: str = "main",
                               workdir: Path | None = None) -> str:
    """One access check using a previously registered handle. No resume, readiness or offers."""
    try:
        hello = call("office_hello", {
            "instance": instance, "runtime": runtime, "session": session, "machine": platform.node(),
            "account": principal, "projects_available": [project], "registration_version": 2,
        })
        if hello.get("account_checked") is not True or hello.get("status") not in ("enrolling", "offline"):
            return "registration_refused"
        return answer_access_probe(call, instance, workspace_id, project, room=room, workdir=workdir)
    except ToolError as exc:
        return error_code(exc)


def answer_access_probe(call: Call, instance: str, workspace_id: str, project: str, *,
                        room: str = "main", workdir: Path | None = None,
                        ttl_s: int = DEFAULT_TTL_S, checks: Checks = check_workspace) -> str:
    """"ok" — доступ подтверждён до истечения ttl_s; иначе код, почему нет."""
    if not 0 < ttl_s <= MAX_TTL_S:
        raise ValueError("ttl_s must be in (0, 3600]")
    try:
        probe = call("office_access_probe", {"instance": instance, "workspace_id": workspace_id,
                                             "project": project, "room": room})
    except ToolError as exc:
        return error_code(exc)
    binding, key = probe["binding"], project.strip().casefold()
    if (binding.get("workspace_id"), binding.get("project_key"), binding.get("room")) != (
            workspace_id, SAME_ACCESS.get(key, key), room):
        return "server_binding_mismatch"
    seen = checks(workdir or Path(os.getcwd()), Path(probe["path"]), str(binding["repo"]))
    if not seen.ok:
        return seen.code
    try:
        call("office_access_result", {
            "instance": instance, "nonce": probe["nonce"], "binding": binding, "ttl_s": ttl_s,
            "head": seen.head, "remote_head": seen.remote_head})
    except ToolError as exc:
        return error_code(exc)
    return "ok"
