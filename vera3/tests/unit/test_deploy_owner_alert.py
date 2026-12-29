"""Сообщение владельцу о сбое CI: простые слова, без команд и названий заданий."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[3] / ".github/workflows/deploy.yml"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="нужен bash")


@pytest.mark.parametrize(("background", "deploy", "code", "says"), [
    ("true", "skipped", "", "проверки после выпуска не прошли"),
    ("false", "skipped", "", "Работает прежняя версия"),
    ("false", "failure", "22", "Работает прежняя версия"),
    ("false", "failure", "12", "Сервер возвращал прежнюю версию"),
    ("false", "failure", "21", "это срочно"),
    ("false", "cancelled", "", "нужно проверить"),
    ("false", "success", "0", "Новая версия остаётся в работе"),
])
def test_owner_gets_a_plain_message(tmp_path: Path, background: str, deploy: str, code: str, says: str) -> None:
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["notify"]["steps"]
    [step] = [step for step in steps if step["name"] == "Написать владельцу"]
    script = tmp_path / "say.sh"
    script.write_bytes(b'curl() { printf "%s\\n" "$@"; }\n' + step["run"].replace("-o /dev/null", "").encode())
    done = subprocess.run(["bash", script.as_posix()], capture_output=True, encoding="utf-8", timeout=30, check=True,
                          env={**os.environ, "BOT_TOKEN": "b", "OWNER_ID": "1", "RUN_URL": "https://run",
                               "CI_BACKGROUND": background, "R_DEPLOY": deploy, "CODE": code})
    text = done.stdout.split("text=", 1)[1]
    assert says in text and "https://run" in text
    assert not any(word in text for word in ("git", "deploy", "test-shard", "код"))
