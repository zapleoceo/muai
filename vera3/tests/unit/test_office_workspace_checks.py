"""Локальные проверки исполнителя на настоящем git: временный репозиторий и голый
«origin» в tmp (office_access_kit.git_repo). Адрес origin — github.com (его и сверяет
проверка), а ls-remote перенаправлен на голый репозиторий url.<base>.insteadOf в тесте."""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from office_access_kit import git, git_repo, ls_remote_via  # noqa: E402
from workspace_checks import check_workspace, normalized_repo  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, Path]:
    return git_repo(tmp_path)


@pytest.mark.parametrize(("url", "name"), [
    ("https://github.com/zapleoceo/muai.git", "zapleoceo/muai"),
    ("https://token@github.com/ZapLeoCeo/Muai/", "zapleoceo/muai"),
    ("git@github.com:zapleoceo/muai.git", "zapleoceo/muai"),
    ("ssh://git@github.com:22/zapleoceo/muai.git", "zapleoceo/muai"),
    ("https://github.com.evil.example/zapleoceo/muai.git", None),
    ("http://github.com/zapleoceo/muai.git", None),
    ("ext::sh -c touch% /tmp/x", None),
    ("https://github.com/zapleoceo/muai/extra", None),
    ("file:///srv/zapleoceo/muai.git", None),
])
def test_only_github_owner_name_remotes_normalize(url: str, name: str | None) -> None:
    assert normalized_repo(url) == name


def test_a_matching_checkout_passes_and_reports_heads(repo) -> None:
    work, origin = repo
    seen = check_workspace(work, work, "ZapLeoCeo/muai", run=ls_remote_via(origin))
    head = git("rev-parse", "HEAD", cwd=work)
    assert (seen.ok, seen.code, seen.head, seen.remote_head) == (True, "ok", head, head)


def test_the_toplevel_must_be_the_bound_root(repo, tmp_path: Path) -> None:
    work, origin = repo
    (work / "sub").mkdir()
    assert check_workspace(work / "sub", work, "zapleoceo/muai", run=ls_remote_via(origin)).ok
    assert check_workspace(work, work / "sub", "zapleoceo/muai", run=ls_remote_via(origin)).code == \
        "wrong_toplevel"
    other = tmp_path / "other"
    git("init", str(other))
    assert check_workspace(other, work, "zapleoceo/muai", run=ls_remote_via(origin)).code == \
        "wrong_toplevel"


def test_another_repository_is_refused(repo) -> None:
    work, origin = repo
    assert check_workspace(work, work, "zapleoceo/other", run=ls_remote_via(origin)).code == "wrong_remote"
    git("remote", "set-url", "origin", "https://gitlab.com/zapleoceo/muai.git", cwd=work)
    assert check_workspace(work, work, "zapleoceo/muai", run=ls_remote_via(origin)).code == "wrong_remote"


def test_no_origin_and_unreachable_origin_fail(repo, tmp_path: Path) -> None:
    work, _ = repo
    seen = check_workspace(work, work, "zapleoceo/muai", run=ls_remote_via(tmp_path / "missing.git"))
    assert (seen.code, seen.remote_head) == ("remote_unreachable", None)
    git("remote", "remove", "origin", cwd=work)
    assert check_workspace(work, work, "zapleoceo/muai").code == "no_origin"


def test_not_a_repository_or_no_directory(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert check_workspace(plain, plain, "zapleoceo/muai").code == "not_a_repo"
    assert check_workspace(tmp_path / "absent", tmp_path, "zapleoceo/muai").code == \
        "no_workspace"


def test_git_runs_without_shell_prompts_or_ext_transport(repo) -> None:
    work, origin = repo
    seen: list[tuple[list[str], dict]] = []

    def spy(argv, **kwargs):  # type: ignore[no-untyped-def]
        seen.append((argv, kwargs))
        return ls_remote_via(origin)(argv, **kwargs)

    check_workspace(work, work, "zapleoceo/muai", run=spy)
    for argv, kwargs in seen:
        assert isinstance(argv, list) and "shell" not in kwargs and kwargs["timeout"] > 0
        assert "protocol.ext.allow=never" in argv and "core.fsmonitor=false" in argv
        assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"


def test_a_missing_git_or_timeout_is_a_code(tmp_path: Path) -> None:
    def missing(argv, **kwargs):  # type: ignore[no-untyped-def]
        raise FileNotFoundError(argv[0])

    def slow(argv, **kwargs):  # type: ignore[no-untyped-def]
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    assert check_workspace(tmp_path, tmp_path, "a/b", run=missing).code == "git_missing"
    assert check_workspace(tmp_path, tmp_path, "a/b", run=slow).code == "git_timeout"
