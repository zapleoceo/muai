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

HALF = '{"type":"assistant","timestamp":"2026-12-24T10:10:00Z","message":{"text":"RAW","usage":'

pytestmark = pytest.mark.skipif(not (shutil.which("bash") and shutil.which("perl")), reason="needs bash and perl")


def line(at: str, ident: str, model: str = "model-a", kind: str = "assistant", output: int = 5) -> str:
    usage = {"input_tokens": 1, "cache_creation_input_tokens": 10, "cache_read_input_tokens": 100,
             "output_tokens": output, "iterations": [{"input_tokens": 1, "output_tokens": output}]}
    said = [{"type": "tool_use", "id": "toolu_1", "input": {"text": "RAW", "usage": [{"input_tokens": 999}]}}]
    return json.dumps({"type": kind, "timestamp": at, "message": {
        "id": ident, "model": model, "role": "assistant", "content": said, "usage": usage}}, separators=(",", ":"))


def cut(text: str, **counters) -> str:
    """The same line with other counters, None removes one."""
    entry = json.loads(text)
    usage = entry["message"]["usage"] | counters
    entry["message"]["usage"] = {name: value for name, value in usage.items() if value is not None}
    return json.dumps(entry, separators=(",", ":"))


def run(tmp_path: Path, *journals: list[str], end: str = "\n") -> subprocess.CompletedProcess[str]:
    paths = []
    for number, lines in enumerate(journals):
        path = tmp_path / f"{number}.jsonl"
        path.write_text("\n".join(lines) + end, encoding="utf-8")
        paths.append(path.as_posix())
    return subprocess.run(["bash", SCRIPT.as_posix(), START, END, *paths], capture_output=True, text=True,
                          encoding="utf-8", timeout=60)


def test_an_answer_is_counted_once_inside_the_period(tmp_path):
    done = run(tmp_path, [
        line("2026-12-24T09:59:59.999Z", "early"), line("2026-12-24T10:00:01Z", "early"),
        line("2026-12-24T10:00:00.000Z", "one"), line("2026-12-24T10:00:02Z", "one", output=7),
        line("2026-12-24T11:00:00.400Z", "two"), line("2026-12-24T11:00:00.500Z", "late"),
        line("2026-12-24T10:10:00Z", "fake", model="<synthetic>"), line("2026-12-24T10:10:00Z", "user", kind="user"),
    ], [line("2026-12-24T10:00:00Z", "one"), line("2026-12-24T10:30:00Z", "sub", model="model-b"), HALF], end="")
    assert done.returncode == 0, done.stderr
    assert "RAW" not in done.stdout + done.stderr
    found = [SessionUsage.model_validate(item) for item in json.loads(done.stdout)]
    assert [(u.model, u.input_tokens, u.cache_read_tokens, u.output_tokens, u.calls) for u in found] == [
        ("model-a", 222, 200, 12, 2), ("model-b", 111, 100, 5, 1)]


def test_nothing_found_is_unknown_and_not_zero(tmp_path):
    done = run(tmp_path, [line("2026-12-24T09:00:00Z", "early")])
    assert (done.returncode, done.stdout) == (1, "")


@pytest.mark.parametrize("counters", [
    {"input_tokens": None}, {"output_tokens": None}, {"input_tokens": "RAW"}, {"output_tokens": "5"},
    {"output_tokens": -1}, {"input_tokens": 1.5}, {"output_tokens": True}, {"input_tokens": []},
    {"cache_read_input_tokens": None}, {"cache_creation_input_tokens": None}])
def test_an_answer_without_a_counter_is_unknown_and_not_zero(tmp_path, counters):
    good, answer = line("2026-12-24T10:00:01Z", "good"), line("2026-12-24T10:00:02Z", "bad")
    done = run(tmp_path, [good, cut(answer, **counters)])
    assert (done.returncode, done.stdout) == (3, "") and "line 2" in done.stderr and "RAW" not in done.stderr
    outside = cut(line("2026-12-24T09:59:00Z", "old"), **counters)
    repeated = cut(line("2026-12-24T10:00:02Z", "old"), **counters)
    assert run(tmp_path, [outside, repeated, good]).returncode == 0


@pytest.mark.parametrize("damaged", [
    HALF, HALF + line("2026-12-24T10:20:00Z", "next"), '{"type":"user","text":"RAW}', "RAW", "\0\0", '{"RAW":1,}'])
def test_a_damaged_line_inside_is_unknown(tmp_path, damaged):
    good = line("2026-12-24T10:00:01Z", "good")
    for lines in ([damaged, good], [good, damaged]):  # a finished last line is not half written
        done = run(tmp_path, lines)
        assert (done.returncode, done.stdout) == (3, "") and "damaged" in done.stderr and "RAW" not in done.stderr


def test_a_complete_line_with_escapes_and_a_blank_line_are_read(tmp_path):
    odd = json.dumps({"type": "user", "text": 'a "quoted" {[\\ \n é', "n": [-1.5e-7, None, True, {}, []]})
    done = run(tmp_path, [odd, "", line("2026-12-24T10:00:01Z", "good")])
    assert done.returncode == 0 and json.loads(done.stdout)[0]["calls"] == 1
