"""Локальные проверки workspace исполнителем перед ответом на пробу доступа (только stdlib).

Проверяет сам процесс, который будет работать: корень репозитория его рабочего каталога —
ровно путь, закреплённый владельцем на сервере; origin — тот самый GitHub-репозиторий
owner/name из привязки; `git ls-remote origin HEAD` проходит учётными данными этого же
процесса. На сервер уходит только итог, head и remote_head.
git запускается списком аргументов, без shell, с таймаутом, без интерактивных запросов,
без fsmonitor и транспорта ext:: (их может задать конфиг чужого репозитория)."""
from __future__ import annotations

import os
import re
import subprocess
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

GIT_TIMEOUT_S = 30.0
GITHUB_HOST = "github.com"
SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_SCP_RE = re.compile(r"^[A-Za-z0-9_.-]+@github\.com:(?P<path>[^\\]+)$")
_NAME_RE = re.compile(r"^[a-z0-9_.-]{1,100}/[a-z0-9_.-]{1,100}$")
Run = Callable[..., Any]


@dataclass(frozen=True)
class CheckResult:
    code: str
    head: str | None = None
    remote_head: str | None = None

    @property
    def ok(self) -> bool:
        return self.code == "ok"


def normalized_repo(url: str) -> str | None:
    """owner/name из https/ssh/scp-адреса github.com; прочие хосты и формы — None."""
    url = url.strip()
    scp = _SCP_RE.match(url)
    if scp:
        path = scp.group("path")
    else:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("https", "ssh") or (parts.hostname or "") != GITHUB_HOST:
            return None
        path = parts.path
    name = path.strip("/").removesuffix(".git").casefold()
    return name if _NAME_RE.match(name) else None


def _same_dir(a: str, b: Path) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def _git(run: Run, path: Path, *args: str) -> str | None:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    argv = ["git", "-c", "core.fsmonitor=false", "-c", "protocol.ext.allow=never",
            "-C", str(path), *args]
    done = run(argv, capture_output=True, text=True, timeout=GIT_TIMEOUT_S, env=env,
               check=False, stdin=subprocess.DEVNULL)
    return done.stdout.strip() if done.returncode == 0 else None


def _sha(value: str | None) -> str | None:
    return value if value and SHA_RE.match(value) else None


def check_workspace(workdir: Path, root: Path, repo: str,
                    run: Run = subprocess.run) -> CheckResult:
    """workdir — где работает исполнитель; root — путь workspace из привязки сервера."""
    try:
        if not workdir.is_dir():
            return CheckResult("no_workspace")
        top = _git(run, workdir, "rev-parse", "--show-toplevel")
        if top is None:
            return CheckResult("not_a_repo")
        if not _same_dir(top, root):
            return CheckResult("wrong_toplevel")
        head = _sha(_git(run, workdir, "rev-parse", "HEAD"))
        origin = _git(run, workdir, "remote", "get-url", "origin")
        if origin is None:
            return CheckResult("no_origin", head)
        if normalized_repo(origin) != repo.strip().casefold():
            return CheckResult("wrong_remote", head)
        listed = _git(run, workdir, "ls-remote", "origin", "HEAD")
        if listed is None:
            return CheckResult("remote_unreachable", head)
        remote_head = _sha(listed.split()[0] if listed.split() else None)
        return CheckResult("ok", head, remote_head)
    except FileNotFoundError:
        return CheckResult("git_missing")
    except subprocess.TimeoutExpired:
        return CheckResult("git_timeout")
