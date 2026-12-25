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
