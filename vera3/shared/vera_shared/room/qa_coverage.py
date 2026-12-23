"""Is a diff read from GitHub the whole change of the exact revision. Decisions only, no I/O.

Every refusal names its own cause. Before this module one message covered an empty answer,
a cut list of files, a binary file and a change longer than one server review.
Nothing here turns an incomplete read into a pass: any doubt raises `Incomplete`.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

Row = dict[str, Any]
#: Files per page of `GET /pulls/{n}/files`, the largest GitHub allows.
PAGE = 100
#: GitHub lists at most 3000 files of a pull request: 30 full pages mean the list may be cut.
PAGES = 30
#: Characters of the change one server review sends to the model (`qa_broker.check`).
LIMIT = 60_000
_FILE = re.compile(r"^(?=diff --git )", re.MULTILINE)
_BINARY = re.compile(r"^(?:Binary files |GIT binary patch)", re.MULTILINE)

#: Causes a reviewer or PM can act on. The text of the card says the same in words.
CAUSES = ("empty", "partial_listing", "listing_cap", "partial_diff", "diff_files_mismatch",
          "binary", "too_long", "github_refused", "stale_sha")


class Incomplete(ValueError):
    """The text is not proven to be the whole change of this revision. No verdict may rest on it."""

    def __init__(self, cause: str, reason: str) -> None:
        super().__init__(reason)
        self.cause = cause


def listed(pages: list[Any], changed: int) -> list[str]:
    """Names of all changed files from the pages of the file list; fails closed on any gap."""
    if any(not isinstance(page, list) for page in pages):
        raise Incomplete("partial_listing", "GitHub вернул список файлов не в ожидаемом виде")
    if len(pages) >= PAGES and len(pages[-1]) >= PAGE:
        raise Incomplete("listing_cap", f"GitHub перечисляет не больше {PAGES * PAGE} файлов")
    names = [str(row.get("filename") or "") for page in pages for row in page]
    if len(names) != changed or len(set(names)) != len(names) or not all(names):
        raise Incomplete("partial_listing", f"GitHub перечислил {len(names)} из {changed} файлов")
    return names


def _name(text: str) -> str:
    return text.partition("\n")[0].rpartition(" b/")[2]


def files_of(patch: str) -> list[str]:
    """Names of the files in a unified diff, in its order."""
    return [_name(text) for text in _FILE.split(patch) if text.startswith("diff --git ")]


def digest(patch: str) -> str:
    return hashlib.sha256(patch.encode()).hexdigest()


def coverage(patch: str, names: list[str], changed: int, *, limit: int = LIMIT) -> Row:
    """Receipt of a complete read, or `Incomplete` with the exact cause.

    `names` come from the paginated file list, `changed` from the pull request itself:
    both must agree with the files of the diff before its length is even considered.
    """
    if not patch.strip():
        raise Incomplete("empty", "GitHub вернул пустой diff")
    if not patch.startswith("diff --git "):
        raise Incomplete("partial_diff", "Diff начинается не с заголовка файла")
    found = files_of(patch)
    if len(found) != changed:
        raise Incomplete("partial_diff", f"GitHub вернул diff по {len(found)} из {changed} файлов")
    if sorted(found) != sorted(names):
        raise Incomplete("diff_files_mismatch", "Файлы diff не совпадают со списком файлов PR")
    binary = [_name(text) for text in _FILE.split(patch) if _BINARY.search(text)]
    if binary:
        raise Incomplete("binary", "Модель не видит двоичные файлы: " + ", ".join(binary[:10]))
    if len(patch) > limit:
        raise Incomplete("too_long", too_long(f"{len(patch)} символов, {changed} файлов", limit))
    return {"files": changed, "chars": len(patch), "digest": digest(patch)}


def too_long(size: str, limit: int = LIMIT) -> str:
    return (f"Diff ({size}) длиннее одного обзора сервера ({limit} символов). "
            "Код не оценён, это не замечание к коду")
