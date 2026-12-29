"""Build one timing snapshot per profile for all workers, without selecting tests."""
from __future__ import annotations

import io
import json
import os
import re
import statistics
import subprocess
import sys
import zipfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# Group counts now and before 29.12.2026: history keeps working right after a change.
PROFILES = {"server": (6, 3), "browser": (8, 5)}
MAX_BYTES = 256_000


def api(path: str) -> bytes:
    return subprocess.run(
        ["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/{path}"],
        check=True, stdout=subprocess.PIPE, timeout=7,
    ).stdout


def read_report(artifact: dict) -> dict[str, float]:
    # Never extract files from a previous run or interpret their contents as commands.
    if artifact["expired"] or artifact["size_in_bytes"] > MAX_BYTES:
        raise ValueError("Expired or oversized timing archive")
    raw = api(f"artifacts/{int(artifact['id'])}/zip")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        info, = archive.infolist()
        if info.filename != "timings.json" or info.file_size > MAX_BYTES:
            raise ValueError("Unexpected timing report")
        data = json.loads(archive.read(info))
    if not isinstance(data, dict) or not data:
        raise ValueError("Empty report")
    for path, seconds in data.items():
        if (not re.fullmatch(r"tests/(?:[A-Za-z0-9_]+/)*test_[A-Za-z0-9_]+\.py", path)
                or type(seconds) not in (float, int) or not 0 <= seconds <= 18000):
            raise ValueError("Invalid sample")
    return data


def sample(artifacts: dict, profile: str, count: int) -> dict[str, float]:
    names = [f"timings-{profile}-{i}" for i in range(1, count + 1)]
    if any(name not in artifacts for name in names):
        return {}
    combined = {}
    with ThreadPoolExecutor(max_workers=count) as pool:
        for report in pool.map(read_report, [artifacts[name] for name in names]):
            if combined.keys() & report.keys():
                raise ValueError("Overlapping shards")
            combined.update(report)
    return combined


def history() -> dict[str, dict[str, float]]:
    # Short PR checks and releases can share a head SHA. Only count runs with timings.
    index = json.loads(api("artifacts?name=timings-server-1&per_page=50"))
    reported = {item["workflow_run"]["id"] for item in index["artifacts"] if not item["expired"]}
    runs = json.loads(api("workflows/deploy.yml/runs?event=pull_request&status=success&per_page=100"))
    seen = set()
    selected = []
    for run in runs["workflow_runs"]:
        if ((run.get("head_repository") or {}).get("full_name") != os.environ["GITHUB_REPOSITORY"]
                or run["id"] not in reported or run["run_attempt"] != 1
                or run["head_sha"] in seen):
            continue
        seen.add(run["head_sha"])
        selected.append(int(run["id"]))
        if len(selected) == 3:
            break
    samples = {profile: defaultdict(list) for profile in PROFILES}
    for run_id in selected:
        listing = json.loads(api(f"runs/{run_id}/artifacts?per_page=100"))
        artifacts = {item["name"]: item for item in listing["artifacts"]}
        for profile, layouts in PROFILES.items():
            count = sum(name.startswith(f"timings-{profile}-") for name in artifacts)
            if count not in layouts:
                continue
            try:
                data = sample(artifacts, profile, count)
            except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError, zipfile.BadZipFile):
                print(f"Ignoring incomplete {profile} timings from {run_id}")
                continue
            for path, seconds in data.items():
                if round(seconds, 3) > 0:
                    samples[profile][path].append(seconds)
    return {profile: {p: round(statistics.median(times), 3) for p, times in rows.items()}
            for profile, rows in samples.items()}


if __name__ == "__main__":
    plan = history()
    for profile, weights in plan.items():
        print(f"{profile}: {len(weights)} measured files")
    Path(sys.argv[1]).write_text(json.dumps(plan, sort_keys=True), encoding="utf-8")
