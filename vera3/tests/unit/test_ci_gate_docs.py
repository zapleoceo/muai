"""Docs gate: code needs a doc change; new MCP tools, variables and tables must be named."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ci_gate_docs.sh"
pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("git") is None, reason="bash and git required",
)

TOOLS = "vera3/services/mcp/src/vera_mcp/room_tools.py"
CODE = "vera3/shared/vera_shared/office/queue.py"
COMPOSE = "vera3/infra/docker-compose.yml"
MIGRATION = "vera3/infra/migrations/200_new.sql"
DOC = "vera3/docs/flags.md"


@pytest.fixture
def repo(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q", "-b", "main")
    git("config", "user.name", "CI test")
    git("config", "user.email", "ci@example.invalid")
    git("config", "commit.gpgsign", "false")
    _write(tmp_path, {
        TOOLS: "async def room_post(text):\n    return text\n",
        CODE: 'import os\n\nLIMIT = os.environ.get("OLD_LIMIT", "1")\n',
        COMPOSE: "services:\n  gateway:\n    environment:\n      OLD_LIMIT: 1\n",
        DOC: "# Flags\n\n`OLD_LIMIT`, `room_post`.\n",
    })
    git("add", ".")
    git("commit", "-qm", "base")
    return tmp_path, git, git("rev-parse", "HEAD")


def _write(root: Path, files: dict[str, str]) -> None:
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")


def _gate(repo, files: dict[str, str], message: str = "change") -> subprocess.CompletedProcess:
    root, git, base = repo
    _write(root, files)
    git("add", ".")
    git("commit", "-qm", message)
    return subprocess.run(["bash", SCRIPT.as_posix(), base, "HEAD"], cwd=root,
                          capture_output=True, text=True, check=False)


#: правка доки, не называющая новых имён
OTHER_DOC = "# Flags\n\n`OLD_LIMIT`, `room_post`. Уточнение.\n"
CHANGED_CODE = 'import os\n\nLIMIT = os.environ.get("OLD_LIMIT", "2")\n'


def test_ordinary_code_change_without_doc_fails(repo):
    result = _gate(repo, {CODE: CHANGED_CODE})
    assert result.returncode == 1
    assert "vera3/docs was not updated" in result.stdout


def test_ordinary_code_change_with_doc_passes(repo):
    result = _gate(repo, {CODE: CHANGED_CODE, DOC: OTHER_DOC})
    assert result.returncode == 0, result.stdout
    assert "docs gate passed" in result.stdout


@pytest.mark.parametrize(("files", "name"), [
    ({TOOLS: "async def room_post(text):\n    return text\n\n\nasync def room_new_tool():\n    pass\n"},
     "room_new_tool"),
    ({CODE: 'import os\n\nLIMIT = os.environ.get("NEW_LIMIT", "1")\n'}, "NEW_LIMIT"),
    ({COMPOSE: "services:\n  gateway:\n    environment:\n      OLD_LIMIT: 1\n      NEW_SWITCH: off\n"},
     "NEW_SWITCH"),
    ({MIGRATION: "CREATE TABLE IF NOT EXISTS office_widgets (id bigint);\n"}, "office_widgets"),
])
def test_new_tool_env_or_table_without_doc_fails(repo, files, name):
    result = _gate(repo, {**files, DOC: OTHER_DOC})
    assert result.returncode == 1
    assert f"'{name}'" in result.stdout


def test_new_names_pass_once_described(repo):
    result = _gate(repo, {
        TOOLS: "async def room_post(text):\n    return text\n\n\nasync def room_new_tool():\n    pass\n",
        MIGRATION: "CREATE TABLE office_widgets (id bigint);\n",
        CODE: 'import os\n\nLIMIT = os.environ.get("NEW_LIMIT", "1")\n',
        DOC: "# Flags\n\n`OLD_LIMIT`, `NEW_LIMIT`, `room_post`, `room_new_tool`, `office_widgets`.\n",
    })
    assert result.returncode == 0, result.stdout


def test_moving_an_existing_tool_is_not_new(repo):
    result = _gate(repo, {
        TOOLS: "",
        "vera3/services/mcp/src/vera_mcp/short_tools.py": "async def room_post(text):\n    return text\n",
        DOC: "# Flags\n\n`OLD_LIMIT`.\n",
    })
    assert result.returncode == 0, result.stdout


def test_marker_skips_the_gate(repo):
    result = _gate(repo, {CODE: 'import os\n\nLIMIT = os.environ.get("NEW_LIMIT", "1")\n'},
                   message="chore: docs-not-needed")
    assert result.returncode == 0
    assert "skipping docs gate" in result.stdout
