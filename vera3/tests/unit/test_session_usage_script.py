"""The script sums the counters of a Claude Code journal and never prints its text."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from vera_mcp.session_usage import SessionUsage

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "session_usage.sh"
START, END = "2026-12-24T10:00:00Z", "2026-12-24T11:00:00.5Z"

pytestmark = pytest.mark.skipif(not (shutil.which("bash") and shutil.which("perl")), reason="needs bash and perl")


def line(at: str, ident: str, model: str = "model-a", kind: str = "assistant", output: int = 5) -> str:
    usage = {"input_tokens": 1, "cache_creation_input_tokens": 10, "cache_read_input_tokens": 100,
             "output_tokens": output, "iterations": [{"input_tokens": 1, "output_tokens": output}]}
    said = [{"type": "tool_use", "id": "toolu_1", "input": {"text": "RAW", "usage": [{"input_tokens": 999}]}}]
    return json.dumps({"type": kind, "timestamp": at, "message": {
        "id": ident, "model": model, "role": "assistant", "content": said, "usage": usage}}, separators=(",", ":"))


def run(tmp_path: Path, *journals: list[str]) -> subprocess.CompletedProcess[str]:
    paths = []
    for number, lines in enumerate(journals):
        path = tmp_path / f"{number}.jsonl"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        paths.append(path.as_posix())
    return subprocess.run(["bash", SCRIPT.as_posix(), START, END, *paths], capture_output=True, text=True,
                          encoding="utf-8", timeout=60)


def test_an_answer_is_counted_once_inside_the_period(tmp_path):
    done = run(tmp_path, [
        line("2026-12-24T09:59:59.999Z", "early"), line("2026-12-24T10:00:01Z", "early"),
        line("2026-12-24T10:00:00.000Z", "one"), line("2026-12-24T10:00:02Z", "one", output=7),
        line("2026-12-24T11:00:00.400Z", "two"), line("2026-12-24T11:00:00.500Z", "late"),
        line("2026-12-24T10:10:00Z", "fake", model="<synthetic>"), line("2026-12-24T10:10:00Z", "user", kind="user"),
        '{"type":"assistant","timestamp":"2026-12-24T10:10:00Z","message":{"usage":',
    ], [line("2026-12-24T10:00:00Z", "one"), line("2026-12-24T10:30:00Z", "sub", model="model-b")])
    assert done.returncode == 0, done.stderr
    assert "RAW" not in done.stdout + done.stderr
    found = [SessionUsage.model_validate(item) for item in json.loads(done.stdout)]
    assert [(u.model, u.input_tokens, u.cache_read_tokens, u.output_tokens, u.calls) for u in found] == [
        ("model-a", 222, 200, 12, 2), ("model-b", 111, 100, 5, 1)]


def test_nothing_found_is_unknown_and_not_zero(tmp_path):
    done = run(tmp_path, [line("2026-12-24T09:00:00Z", "early")])
    assert (done.returncode, done.stdout) == (1, "")
