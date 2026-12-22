"""Инструменты `vera/github`: GitHub Actions — запуски, джобы, логи, перезапуск, ручной старт."""
from __future__ import annotations

import re
from typing import Any

from vera_hub.github_api import GithubApi, GithubFailure
from vera_hub.github_args import (
    FLAG,
    ID,
    PAGE,
    REPO,
    SHA,
    STR,
    Request,
    Tool,
    ToolInputError,
    choice_arg,
    flag_arg,
    given,
    int_arg,
    obj_schema,
    page_args,
    ref_arg,
    repo_url,
    sha_arg,
)
from vera_hub.github_shapes import pick

MAX_LOGS = 5
MAX_INPUTS = 25
_FAILED = ("failure", "timed_out", "startup_failure")
_STATUS = ("queued", "in_progress", "completed", "success", "failure", "cancelled", "skipped",
           "action_required")
_WORKFLOW = re.compile(r"[A-Za-z0-9_.-]{1,100}\.ya?ml")


def _run_url(a: dict[str, Any]) -> str:
    return f"{repo_url(a)}/actions/runs/{int_arg(a, 'run_id', 1, 2**53)}"


def _tail(a: dict[str, Any]) -> int:
    return int_arg(a, "tail_bytes", 1000, 200_000, 20_000)


def _runs(a: dict[str, Any]) -> Request:
    status = choice_arg(a, "status", _STATUS) if a.get("status") is not None else None
    return Request("GET", f"{repo_url(a)}/actions/runs", given(
        branch=ref_arg(a, "branch", False), head_sha=sha_arg(a, "head_sha", False),
        status=status, **page_args(a)))


async def _job_log(api: GithubApi, a: dict[str, Any]) -> dict[str, Any]:
    job = int_arg(a, "job_id", 1, 2**53)
    return await api.log_tail(f"{repo_url(a)}/actions/jobs/{job}/logs", _tail(a))


async def _failed_logs(api: GithubApi, a: dict[str, Any]) -> dict[str, Any]:
    limit = _tail(a)
    jobs = await api.pages(f"{_run_url(a)}/jobs", "jobs", {"filter": "latest"})
    failed = [j for j in jobs if j.get("conclusion") in _FAILED and isinstance(j.get("id"), int)]
    items = []
    for job in failed[:MAX_LOGS]:
        head = pick(job, ("id", "name", "conclusion", "html_url"))
        try:
            log = await api.log_tail(f"{repo_url(a)}/actions/jobs/{job['id']}/logs", limit)
        except GithubFailure as exc:  # лог одного джоба мог истечь: остальные всё равно нужны
            log = {"log": None, **exc.answer(_READ)}
        items.append({**head, **log})
    return {"failed_jobs": len(failed), "items": items,
            "not_shown": [pick(j, ("id", "name")) for j in failed[MAX_LOGS:]]}


async def _rerun(api: GithubApi, a: dict[str, Any]) -> dict[str, Any]:
    failed_only = flag_arg(a, "failed_only", True)
    await api.send(Request("POST", _run_url(a) + ("/rerun-failed-jobs" if failed_only
                                                  else "/rerun")))
    return {"restarted": a["run_id"], "failed_only": failed_only}


async def _dispatch(api: GithubApi, a: dict[str, Any]) -> dict[str, Any]:
    workflow, inputs = a.get("workflow"), a.get("inputs", {})
    if not isinstance(workflow, str) or not _WORKFLOW.fullmatch(workflow):
        raise ToolInputError("workflow: file name such as deploy.yml")
    if (not isinstance(inputs, dict) or len(inputs) > MAX_INPUTS
            or any(not isinstance(v, str) or len(v) > 5000 for v in inputs.values())):
        raise ToolInputError(f"inputs: up to {MAX_INPUTS} text values")
    await api.send(Request("POST", f"{repo_url(a)}/actions/workflows/{workflow}/dispatches",
                           body={"ref": ref_arg(a, "ref"), "inputs": inputs}))
    return {"started": workflow, "note": "the run appears in ci_runs in a few seconds"}


_READ, _WRITE = "Actions: read", "Actions: write"
_TAIL = {"type": "integer", "minimum": 1000, "maximum": 200_000,
         "description": "how much of the end of a log to return, 20000 by default"}
TOOLS = (
    Tool("ci_workflows", "GitHub Actions workflows of a repository: name, file, state.",
         obj_schema({"repo": REPO, **PAGE}, ("repo",)), _READ,
         build=lambda a: Request("GET", f"{repo_url(a)}/actions/workflows", page_args(a)),
         view="workflows"),
    Tool("ci_runs", "GitHub Actions runs, filter by branch, head sha or status.",
         obj_schema({"repo": REPO, "branch": STR, "head_sha": SHA, "status": {"enum": [*_STATUS]},
                     **PAGE}, ("repo",)), _READ, build=_runs, view="runs"),
    Tool("ci_jobs", "Jobs and steps of one Actions run.",
         obj_schema({"repo": REPO, "run_id": ID, **PAGE}, ("repo", "run_id")), _READ,
         build=lambda a: Request("GET", f"{_run_url(a)}/jobs", page_args(a)), view="jobs"),
    Tool("ci_failed_logs", f"End of the logs of failed jobs of one run, up to {MAX_LOGS} jobs; "
         "`truncated` marks a log whose beginning is cut.",
         obj_schema({"repo": REPO, "run_id": ID, "tail_bytes": _TAIL}, ("repo", "run_id")), _READ,
         run=_failed_logs),
    Tool("ci_job_log", "End of the log of one finished job (job id from ci_jobs).",
         obj_schema({"repo": REPO, "job_id": ID, "tail_bytes": _TAIL}, ("repo", "job_id")), _READ,
         run=_job_log),
    Tool("ci_rerun", "Run a finished run again: its failed jobs, or all with failed_only = false. "
         "Rerunning an old deploy run deploys the old code.",
         obj_schema({"repo": REPO, "run_id": ID, "failed_only": FLAG}, ("repo", "run_id")),
         _WRITE, run=_rerun, write=True, destructive=True),
    Tool("workflow_dispatch", "Start a workflow by hand on a branch or tag. The workflow must "
         "allow workflow_dispatch; it may deploy, so check what it does first.",
         obj_schema({"repo": REPO, "workflow": STR, "ref": STR,
                     "inputs": {"type": "object", "additionalProperties": STR}},
                    ("repo", "workflow", "ref")),
         _WRITE, run=_dispatch, write=True, destructive=True),
)
