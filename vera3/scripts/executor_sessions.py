"""Маяки живых сессий Claude и передача им задачи (канарейка A, Dot room #8903).

Сессия держит фоновую команду `office_session_wait.py`; пока она жива, её маяк
`~/.vera/office_sessions/<session>.json` обновляется каждые BEACON_EVERY_S. Свежий маяк
(не старше BEACON_TTL_S, процесс жив) с рабочим деревом git — условие accept; офер
непрозрачен, поэтому проект сверяется после accept (нет сессии с ним — fenced release).
Затем клиент кладёт `<session>.task.json`; команда сессии
печатает задачу и выходит — сессия просыпается и забирает аренду своим экземпляром
(takeover → событие rebind: это и есть ACK подхвата, его видит сервер). Только stdlib;
секретов в файлах нет (ни токена, ни handle экземпляра клиента)."""
from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

SESSIONS_DIR = Path.home() / ".vera" / "office_sessions"
BEACON_EVERY_S = 10.0
BEACON_TTL_S = 30.0
GIT_TIMEOUT_S = 10.0


@dataclass(frozen=True)
class Beacon:
    session: str
    workspace: str
    projects: tuple[str, ...]
    pid: int
    updated_at: float


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def beacon_path(session: str, root: Path = SESSIONS_DIR) -> Path:
    return root / f"{session}.json"


def task_path(session: str, root: Path = SESSIONS_DIR) -> Path:
    return root / f"{session}.task.json"


def write_beacon(beacon: Beacon, root: Path = SESSIONS_DIR) -> None:
    _write_json(beacon_path(beacon.session, root), {**asdict(beacon),
                                                    "projects": list(beacon.projects)})


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        # Байты: кодировка консоли Windows бывает не той, что у Python, и расшифровка падала.
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True,
                             timeout=GIT_TIMEOUT_S, check=False).stdout
        return str(pid).encode() in out
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def git_toplevel(path: str) -> str | None:
    try:
        done = subprocess.run(["git", "-C", path, "rev-parse", "--show-toplevel"],
                              capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
                              check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def _same_dir(a: str, b: str) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def fresh_sessions(root: Path = SESSIONS_DIR, now: float | None = None) -> list[Beacon]:
    """Свежие маяки живых сессий (не старше BEACON_TTL_S, процесс жив, без переданной
    задачи), чей workspace — корень рабочего дерева git."""
    if not root.is_dir():
        return []
    at = time.time() if now is None else now
    found: list[Beacon] = []
    for path in sorted(root.glob("*.json")):
        if path.name.endswith(".task.json"):
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            beacon = Beacon(str(raw["session"]), str(raw["workspace"]),
                            tuple(str(p) for p in raw["projects"]), int(raw["pid"]),
                            float(raw["updated_at"]))
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if (0 <= at - beacon.updated_at <= BEACON_TTL_S and _pid_alive(beacon.pid)
                and not task_path(beacon.session, root).exists()):
            top = git_toplevel(beacon.workspace)
            if top is not None and _same_dir(top, beacon.workspace):
                found.append(beacon)
    return found


def fresh_session_for(project: str | None, root: Path = SESSIONS_DIR,
                      now: float | None = None) -> Beacon | None:
    """Свежий маяк живой сессии, заявившей этот проект."""
    if not project:
        return None
    key = project.strip().casefold()
    return next((b for b in fresh_sessions(root, now)
                 if key in {p.strip().casefold() for p in b.projects}), None)


def hand_over(session: str, task: dict[str, Any], root: Path = SESSIONS_DIR) -> None:
    _write_json(task_path(session, root), task)


def take_task(session: str, root: Path = SESSIONS_DIR) -> dict[str, Any] | None:
    path = task_path(session, root)
    try:
        task = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    path.unlink(missing_ok=True)
    return task
