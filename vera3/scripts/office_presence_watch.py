"""Наблюдатель присутствия: один на компьютер, раз в секунду сверяет сессии и шлёт их состояние в Офис.

Смена состояния уходит сразу, повтор раз в BEAT_S. О сессиях Claude Code сообщает его ключ, о сессиях
Codex ключ Codex: чужому ключу сервер не верит. Ключ читается при каждой отправке и нигде не сохраняется. Без живых сессий процесс завершается, следующий хук поднимет его снова."""
from __future__ import annotations

import contextlib
import http.client
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from office_presence import HOME, STOP
from office_presence_state import CLOSED, Sessions

TICK_S = 1.0
BEAT_S = 30.0  # как vera_shared.office.live_signal.BEAT_S
RETRY_S = 5.0
IDLE_EXIT_S = 600.0
CODEX_CHECK_S = 10.0
TIMEOUT_S = 5.0
SERVER = "vera-room"
USER_AGENT = "vera-presence/1"  # Cloudflare отвечает 403 на Python-urllib


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib повторил бы запрос по новому адресу вместе с ключом. Без перехода ответ 30x считается сбоем."""

    def redirect_request(self, *_args):
        return None


OPENER = urllib.request.build_opener(_NoRedirect)


def _claude(folder: Path) -> tuple[str, str]:
    usual = folder == Path.home() / ".claude"  # своя папка настроек держит этот файл внутри
    path = (Path.home() if usual else folder) / ".claude.json"
    server = json.loads(path.read_text(encoding="utf-8"))["mcpServers"][SERVER]
    return server["url"], server["headers"]["Authorization"]


def _codex(folder: Path) -> tuple[str, str]:
    import tomllib

    server = tomllib.loads((folder / "config.toml").read_text(encoding="utf-8"))["mcp_servers"][SERVER]
    if variable := server.get("bearer_token_env_var"):
        return server["url"], f"Bearer {os.environ[variable]}"
    if variable := server.get("env_http_headers", {}).get("Authorization"):
        return server["url"], os.environ[variable]
    return server["url"], server["http_headers"]["Authorization"]


def access(kind: str, folder: str | Path | None) -> tuple[str, str] | None:
    """Адрес и Authorization подключения vera-room этой программы. None: своего ключа у неё нет
    или адрес не https."""
    try:
        url, authorization = (_codex if kind == "codex" else _claude)(Path(folder or ""))
        return (url.rstrip("/"), authorization) if url.startswith("https://") else None
    except (ImportError, OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def send(client: tuple[str, str | None], states: dict[str, str]) -> bool:
    if (found := access(*client)) is None:
        return False
    url, authorization = found
    request = urllib.request.Request(
        url + "/presence", data=json.dumps({"sessions": states}).encode(), method="POST",
        headers={"Authorization": authorization, "Content-Type": "application/json", "User-Agent": USER_AGENT})
    try:
        with OPENER.open(request, timeout=TIMEOUT_S):
            return True
    except (OSError, ValueError, http.client.HTTPException):
        return False


def codex_running() -> bool:
    command = ["tasklist", "/fi", "imagename eq codex.exe", "/nh"] if os.name == "nt" else ["pgrep", "-x", "codex"]
    try:
        out = subprocess.run(command, capture_output=True, timeout=TIMEOUT_S, check=False,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return True
    return b"codex" in out.lower() if os.name == "nt" else bool(out.strip())


def only_one(home: Path):
    """Замок на время жизни процесса. None: наблюдатель уже есть."""
    handle = open(home / "lock", "a+b")  # noqa: SIM115
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


class Watcher:
    def __init__(self, home: Path = HOME) -> None:
        self.home = home
        saved = None
        with contextlib.suppress(OSError, ValueError):
            saved = json.loads((home / "sessions.json").read_text(encoding="utf-8"))
        self.sessions = Sessions(saved)
        self.sent: dict[str, str] = {}
        self.beat_at: dict[tuple, float] = {}
        self.failed_at: dict[tuple, float] = {}
        self.codex_at = float("-inf")
        self.codex, self.used_at = True, time.monotonic()

    def _collect(self) -> bool:
        paths = sorted((self.home / "events").glob("*.json"))
        for path in paths:
            with contextlib.suppress(OSError, ValueError, AttributeError):
                self.sessions.apply(json.loads(path.read_text(encoding="utf-8")), time.time())
            with contextlib.suppress(OSError):
                path.unlink()
        return bool(paths)

    def _due(self, client: tuple, beat: bool) -> dict[str, str]:
        states = self.sessions.states(client)
        changed = {ident: state for ident, state in states.items() if self.sent.get(ident, CLOSED) != state}
        if beat:
            changed.update({ident: state for ident, state in states.items() if state != CLOSED})
        return changed

    def _report(self, client: tuple, now: float) -> None:
        if now - self.failed_at.get(client, float("-inf")) < RETRY_S:
            return
        beat = now - self.beat_at.get(client, float("-inf")) >= BEAT_S
        if not (due := self._due(client, beat)):
            return
        if not send(client, due):
            self.failed_at[client] = now
            return
        self.sent.update(due)
        if beat:
            self.beat_at[client] = now

    def tick(self) -> bool:
        """False: живых сессий давно нет или установщик просит выйти."""
        if (self.home / STOP).exists():
            return False
        now = time.monotonic()
        (self.home / "alive").touch()
        fresh = self._collect()
        if self.sessions.has("codex") and now - self.codex_at >= CODEX_CHECK_S:
            self.codex, self.codex_at = codex_running(), now
        self.sessions.refresh(time.time(), self.codex)
        for client in self.sessions.clients():
            self._report(client, now)
        if fresh:
            with contextlib.suppress(OSError):
                (self.home / "sessions.json").write_text(json.dumps(self.sessions.items), encoding="utf-8")
        if fresh or self.sessions.has("claude") or self.sessions.has("codex"):
            self.used_at = now
        return now - self.used_at < IDLE_EXIT_S


def main() -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    if (lock := only_one(HOME)) is None:
        return
    with lock:
        watcher = Watcher()
        while watcher.tick():
            time.sleep(TICK_S)


if __name__ == "__main__":
    main()
