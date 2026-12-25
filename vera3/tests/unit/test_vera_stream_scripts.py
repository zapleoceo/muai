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


def _dump_step(tmp_path, *, marks, dump, limit="6h"):
    script = (SCRIPTS / "vera-stream-run").read_text(encoding="utf-8")
    block = script[script.index("dump=(docker"):script.index("# The dump is complete")]
    if marks:
        (tmp_path / "marks").mkdir()
    docker = tmp_path / "docker"
    docker.write_text(f"#!/bin/bash\n{dump}\n", encoding="utf-8", newline="\n")
    docker.chmod(0o755)
    (tmp_path / "tool.sh").write_text('shift 4; "$@" | tee /dev/null\nexit "${PIPESTATUS[0]}"\n',
                                      encoding="utf-8", newline="\n")
    return (f"PATH=$PWD:$PATH MAX_DUMP={limit} APP=a CONTAINER=c ROLE=vera DB=vera PROJECT=vera snap=1 excl=()\n"
            "MARK_TOOL=tool.sh MARK_DIR=marks\n" + block)


@pytest.mark.parametrize("marks", [True, False])
@pytest.mark.parametrize("code", [0, 3])
def test_dump_bytes_and_exit_code_do_not_depend_on_marks(tmp_path, marks, code):
    step = _dump_step(tmp_path, marks=marks, dump=f"printf dump; exit {code}")
    done = subprocess.run(["bash", "-euo", "pipefail", "-s"], input=step.encode(), cwd=tmp_path, capture_output=True)
    assert (done.stdout, done.returncode) == (b"dump", code)


def test_stalled_reader_is_cut_by_the_limit_with_marks_on(tmp_path):
    step = _dump_step(tmp_path, marks=True, dump="exec cat /dev/zero", limit="1s")
    (tmp_path / "step.sh").write_text(step, encoding="utf-8", newline="\n")
    reader = subprocess.Popen(["bash", "-euo", "pipefail", "step.sh"], cwd=tmp_path, stdout=subprocess.PIPE)
    try:
        assert reader.wait(timeout=20) == 124  # nobody reads stdout
    finally:
        reader.kill()
        reader.stdout.close()
