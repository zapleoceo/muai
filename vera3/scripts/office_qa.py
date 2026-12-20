"""Acer scheduled QA pass. Only GitHub reads, no checkout or execution of submitted code."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOM_URL = "https://dima.veranda.my/mcp"
PROBES = {"muai": "https://my.zapleo.com/login", "AIbroker": "https://aib.zapleo.com/healthz", "sniffer": None}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def gh(repo, path, accept="application/vnd.github+json"):
    if repo not in PROBES:
        raise ValueError("Unsupported repository")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("VERA_", "ROOM_", "BROKER_"))}
    raw = subprocess.run(["gh", "api", f"repos/zapleoceo/{repo}/{path}", "-H", f"Accept: {accept}"],
                         shell=False, check=True, timeout=30, env=env, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout
    return json.loads(raw) if accept.endswith("+json") else raw.decode("utf-8", errors="replace")


def run(repo, sha, event, pr):
    workflow = "quality.yml" if repo == "sniffer" and event == "pull_request" else "deploy.yml"
    runs = gh(repo, f"actions/workflows/{workflow}/runs?event={event}&head_sha={sha}&per_page=10")
    for r in runs["workflow_runs"]:
        if r["head_sha"] != sha or r["event"] != event:
            continue
        if event == "pull_request" and not any(p["number"] == pr for p in r["pull_requests"]):
            continue
        if event == "push" and r["head_branch"] != "master":
            continue
        return r["id"] if r["conclusion"] == "success" else None
    return None


def production(repo, merge, deploy):
    jobs = gh(repo, f"actions/runs/{deploy}/jobs?per_page=100")["jobs"]
    name = "deploy на Hetzner" if repo == "sniffer" else "deploy"
    job = next(j for j in jobs if j["name"] == name and j["conclusion"] == "success")
    if repo == "sniffer":
        logs = gh(repo, f"actions/jobs/{job['id']}/logs", "application/octet-stream")
        return ("коммит: " + merge in logs and "импорт модулей: ок" in logs
                and "интерфейс отвечает:" in logs and "интерфейс поднят, но не настроен" not in logs)
    # Both deploy.yml workflows compare deployed-sha with GITHUB_SHA before reporting success.
    request = urllib.request.Request(PROBES[repo], headers={"User-Agent": "Office-QA/1"})
    with urllib.request.build_opener(NoRedirect).open(request, timeout=10) as response:
        return response.status == 200


def process(item, mcp):
    repo, pr, sha = item["repo"], item["pr"], item["sha"]
    if repo not in PROBES or type(pr) is not int or pr <= 0 or not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("Invalid submission")
    ref = {"task_id": item["task_id"], "revision": item["revision"]}
    if item["state"] == "qa_running":
        return mcp("qa_check", {**ref, "base": item["base"], "tree": item["tree"], "ci": item["ci"], "diff": ""})
    path = f"pulls/{pr}"
    pull = gh(repo, path)
    if (pull["head"]["sha"] != sha or pull["base"]["ref"] != "master"
            or pull["head"]["repo"]["full_name"].lower() != f"zapleoceo/{repo}".lower()):
        return None
    ci = run(repo, sha, "pull_request", pr)
    if not ci:
        return None
    merge = pull["merge_commit_sha"]
    if not merge or not re.fullmatch("[0-9a-f]{40}", merge):
        return None
    commit = gh(repo, f"git/commits/{merge}")
    tree = commit["tree"]["sha"]
    parents = [p["sha"] for p in commit["parents"]]
    if item["state"] == "qa_passed":
        if not pull["merged"] or tree != item["tree"] or ci != item["ci"] or parents[0] != item["base"]:
            return None
        deploy = run(repo, merge, "push", pr)
        if deploy and production(repo, merge, deploy):
            return mcp("qa_delivery", {**ref, "sha": sha, "tree": tree, "merge": merge,
                                       "ci": ci, "deploy": deploy, "probe": 200})
        return None
    base = pull["base"]["sha"]
    if pull["state"] != "open" or pull["draft"] or parents != [base, sha]:
        return None
    # Immutable compare, never read a mutable branch as the reviewed patch.
    diff = gh(repo, f"compare/{base}...{sha}", "application/vnd.github.diff")
    if len(diff) > 60000 or "Binary files " in diff or diff.count("diff --git ") != pull["changed_files"]:
        diff = ""  # Route an incomplete review to exactly one human agent.
    return mcp("qa_check", {**ref, "ci": ci, "base": base, "tree": tree, "diff": diff})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--pm-dir", type=Path, required=True)
    parser.add_argument("--url", choices=[ROOM_URL], default=ROOM_URL)
    args = parser.parse_args()
    sys.path.insert(0, str(args.pm_dir.resolve(strict=True)))
    from room_mcp_client import call_tool
    token = os.environ.pop("VERA_QA_TOKEN")
    opener = urllib.request.build_opener(NoRedirect).open

    def mcp(name, payload):
        return call_tool(args.url, token, name, payload, timeout=45, opener=opener)

    after = 0
    errors = 0
    while True:
        items = mcp("qa_pending", {"after": after})["items"]
        for item in items:
            try:
                result = process(item, mcp)
                if result:
                    print(item["revision"], result["status"])
            except Exception as exc:
                print(item["revision"], type(exc).__name__, file=sys.stderr)
                errors += 1
        if len(items) < 30:
            break
        after = items[-1]["revision"]
    return int(bool(errors))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(type(error).__name__, file=sys.stderr)
        sys.exit(1)

