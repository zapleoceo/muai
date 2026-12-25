"""Скрипты потока копий: приходят на сервер из репозитория, поэтому проверяются здесь."""
import re
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
PROJECT = re.compile(r"project=(\w+)")


@pytest.mark.parametrize("name", ["vera-stream", "vera-stream-run"])
def test_script_is_valid_and_has_unix_line_ends(name):
    text = (SCRIPTS / name).read_bytes()
    assert b"\r" not in text
    subprocess.run(["bash", "-n"], input=text, check=True)


def test_both_scripts_know_the_same_projects():
    allowed = set(PROJECT.findall((SCRIPTS / "vera-stream").read_text(encoding="utf-8")))
    run = (SCRIPTS / "vera-stream-run").read_text(encoding="utf-8")
    assert allowed and allowed == set(re.findall(r"^    (\w+)\)$", run, re.M))


@pytest.mark.parametrize("command", ["", "stream other", "stream vera; id", "stream vera extra"])
def test_unknown_command_is_refused(command):
    done = subprocess.run(["bash", "-s"], input=(SCRIPTS / "vera-stream").read_bytes(),
                          env={"SSH_ORIGINAL_COMMAND": command, "PATH": "/usr/bin:/bin"}, capture_output=True)
    assert done.returncode == 64 and b"denied" in done.stderr


@pytest.mark.parametrize(("marks", "expected"), [(True, "marked vera db -- timeout"), (False, "timeout")])
def test_dump_goes_through_the_mark_tool_only_when_marks_are_on(tmp_path, marks, expected):
    script = (SCRIPTS / "vera-stream-run").read_text(encoding="utf-8")
    block = script[script.index("dump=(timeout"):script.index("# The dump is complete")]
    if marks:
        (tmp_path / "marks").mkdir()
    (tmp_path / "tool.sh").write_text('shift; echo "marked $*"\n', encoding="utf-8", newline="\n")
    head = ("timeout() { echo timeout; }\nMAX_DUMP=6h APP=a CONTAINER=c ROLE=vera DB=vera PROJECT=vera snap=1 excl=()\n"
            "MARK_TOOL=tool.sh MARK_DIR=marks\n")
    done = subprocess.run(["bash", "-euo", "pipefail", "-s"], input=(head + block).encode(), cwd=tmp_path,
                          capture_output=True, check=True)
    assert done.stdout.decode().startswith(expected)
