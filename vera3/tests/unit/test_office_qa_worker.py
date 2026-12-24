import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("worker", Path(__file__).resolve().parents[2]/"scripts"/"office_qa.py")
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)
HEAD, BASE, TREE, MERGE = (a * 40 for a in "abcd")


@pytest.mark.parametrize("fault", ["head", "tree", "base", "pr", "ci", "deploy", "probe", None])
def test_worker_delivery(monkeypatch, fault):
    item = {"state": "qa_passed", "task_id": "task", "revision": 2, "repo": "muai", "pr": 1,
            "sha": HEAD, "base": BASE, "ci": 100, "tree": TREE}

    def gh(repo, path):
        if path == "pulls/1":
            return {"head": {"sha": BASE if fault == "head" else HEAD, "repo": {"full_name": "zapleoceo/muai"}},
                    "base": {"ref": "master"}, "merge_commit_sha": MERGE, "merged": True}
        if path.startswith("git/commits/"):
            return {"tree": {"sha": BASE if fault == "tree" else TREE},
                    "parents": [{"sha": HEAD if fault == "base" else BASE}, {"sha": HEAD}]}
        push = "event=push" in path
        return {"workflow_runs": [{"head_sha": MERGE if push else HEAD, "event": "push" if push else "pull_request",
                "pull_requests": [{"number": 2 if fault == "pr" else 1}], "head_branch": "master",
                "id": 101 if push else 100, "conclusion": "failure" if fault == ("deploy" if push else "ci")
                else "success"}]}

    monkeypatch.setattr(worker, "gh", gh)
    monkeypatch.setattr(worker, "production", lambda *_: fault != "probe")
    result = worker.process(item, lambda name, payload: (name, payload))
    if fault:
        assert result is None
    else:
        assert result == ("qa_delivery", {"task_id": "task", "revision": 2, "sha": HEAD, "tree": TREE,
                                          "merge": MERGE, "ci": 100, "deploy": 101, "probe": 200})
