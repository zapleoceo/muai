"""One timing plan per job matrix, without changing collected test membership."""
from __future__ import annotations

import importlib.util
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from ci_shard import assign, file_weights

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("history", ROOT / "vera3/scripts/ci_timing_history.py")
history = importlib.util.module_from_spec(spec)
spec.loader.exec_module(history)


def archive(data, filename="timings.json"):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr(filename, json.dumps(data))
    return buffer.getvalue()


def test_history_uses_complete_separate_profiles_and_medians(monkeypatch):
    repo = "owner/repo"
    monkeypatch.setenv("GITHUB_REPOSITORY", repo)
    common = {"head_repository": {"full_name": repo}, "head_branch": "release/sample", "run_attempt": 1}
    runs = [dict(common, id=i, head_sha=str(i)) for i in range(1, 6)]
    runs[0]["head_repository"] = {"full_name": "other/repo"}
    runs[1]["run_attempt"] = 2
    runs.insert(0, dict(common, id=6, head_sha="3"))
    answers = {
        "artifacts?name=timings-server-1&per_page=50": json.dumps({
            "artifacts": [{"workflow_run": {"id": i}, "expired": False} for i in range(1, 6)]}),
        "workflows/deploy.yml/runs?event=pull_request&status=success&per_page=100":
            json.dumps({"workflow_runs": runs}),
    }
    for run, value in [(3, 3), (4, 90), (5, 5)]:
        items = []
        for profile, count, offset in [("server", 3, 0), ("browser", 5, 10)]:
            for part in range(1, count + 1):
                if profile == "browser" and run == 4 and part == 5:
                    continue
                key = run * 100 + offset + part
                items.append({"id": key, "name": f"timings-{profile}-{part}", "expired": False, "size_in_bytes": 400})
                answers[f"artifacts/{key}/zip"] = archive({f"tests/unit/test_{part}.py": value + offset})
        answers[f"runs/{run}/artifacts?per_page=100"] = json.dumps({"artifacts": items})
    monkeypatch.setattr(history, "api", answers.__getitem__)
    weights = history.history()
    assert weights["server"] == {f"tests/unit/test_{i}.py": 5 for i in range(1, 4)}
    assert weights["browser"] == {f"tests/unit/test_{i}.py": 14 for i in range(1, 6)}


@pytest.mark.parametrize("data", [{"tests/unit/test_a.py": -1}, {"tests/unit/test_a.py": True},
                                  {"tests/unit/test_a.py": float("inf")}, {"../test_other.py": 7}, {}])
def test_reject_unknown_reports(monkeypatch, data):
    monkeypatch.setattr(history, "api", lambda _: archive(data))
    with pytest.raises(ValueError):
        history.read_report({"id": 1, "expired": False, "size_in_bytes": 200})


def test_no_duplicate_files_or_partial_plans(monkeypatch):
    monkeypatch.setattr(history, "read_report", lambda _: {"tests/test_same.py": 1})
    assert not history.sample({"timings-server-1": {}}, "server", 2)
    with pytest.raises(ValueError, match="Overlapping"):
        history.sample({"timings-server-1": {}, "timings-server-2": {}}, "server", 2)


@pytest.mark.parametrize("count", [3, 5])
def test_all_items_kept_once_on_different_workers(monkeypatch, tmp_path, count):
    root_spec = importlib.util.spec_from_file_location("test_root_plugins", ROOT / "vera3/tests/conftest.py")
    root_fixtures = importlib.util.module_from_spec(root_spec)
    root_spec.loader.exec_module(root_fixtures)

    paths = [f"tests/unit/test_{i}.py" for i in range(30)]
    weights = {p: 10 if i % count == 0 else 1 for i, p in enumerate(sorted(paths))}
    items = [SimpleNamespace(nodeid=f"{p}::test_case[{j}]") for p in paths for j in range(2)]
    config = SimpleNamespace(hook=SimpleNamespace(pytest_deselected=lambda items: None))
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"browser" if count == 5 else "server": weights}), encoding="utf-8")
    monkeypatch.setenv("CI_TIMING_PLAN", str(plan))
    monkeypatch.setenv("CONSOLE_E2E", "1" if count == 5 else "0")
    selected = []
    for shard in range(1, count + 1):
        monkeypatch.setenv("PYTEST_SHARD", f"{shard}/{count}")
        batch = list(items if shard % 2 else reversed(items))
        root_fixtures.pytest_collection_modifyitems(config, batch)
        selected.extend(i.nodeid for i in batch)
        assert all(assign(weights, count)[i.nodeid.split("::")[0]] == shard for i in batch)
    assert sorted(selected) == sorted(i.nodeid for i in items)
    # A missing plan on a partial rerun must not silently reassign entire files.
    plan.unlink()
    with pytest.raises(FileNotFoundError):
        root_fixtures.pytest_collection_modifyitems(config, list(items))

    def slowest(plan):
        return max(sum(weights[p] for p in paths if plan[p] == k) for k in range(1, count + 1))

    assert slowest(assign(weights, count)) < slowest(assign(file_weights(paths, {}), count))


def test_shared_plan_is_only_used_for_full_profiles():
    jobs = yaml.safe_load((ROOT / ".github/workflows/deploy.yml").read_text(encoding="utf-8"))["jobs"]
    [plan] = [s for s in jobs["quality"]["steps"] if s.get("id") == "timings"]
    assert "GITHUB_RUN_ATTEMPT" in plan["run"] and "ci-shard-plan" in plan["run"]
    assert "echo '{}'" in plan["run"]
    for job, key in [("test-shard", "server"), ("console-e2e", "browser")]:
        assert "quality" in jobs[job]["needs"]
        [download] = [s for s in jobs[job]["steps"] if s.get("with", {}).get("name") == "ci-shard-plan"]
        [step] = [s for s in jobs[job]["steps"] if "CI_TIMING_PLAN" in s.get("env", {})]
        assert step["env"]["CI_TIMING_PLAN"] == download["with"]["path"] + "/plan.json"
        assert "timings.json" in step["env"]["CI_TIMING_REPORT"]
        if key == "browser":
            assert "full_browser == 'true'" in step["if"]
            assert download["if"] == step["if"]
