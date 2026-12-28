"""Small visual-only changes pass ОТК by rule, without a model turn. Decisions only, no I/O.

The rule reads the exact diff and fails closed: any doubt sends the change to the model reviewer.
It never looks at the author's words or at the card, so nobody can talk a change into it.
"""
from __future__ import annotations

import re

#: Added and removed lines of CSS together. A bigger change is read by a model.
MAX_LINES = 60
_FILE = re.compile(r"^(?=diff --git )", re.MULTILINE)
_HEADER = re.compile(r"^diff --git a/(\S+) b/(\S+)$")
_STYLE = re.compile(r"^vera3/services/dashboard/src/dashboard/(?:[\w.-]+/)*static/css/[\w.-]+\.css$")
# A new or removed file, a rename, another mode or a binary is not a small edit of the look.
_SHAPE = ("new file mode", "deleted file mode", "old mode", "new mode", "rename ", "copy ",
          "Binary files ", "GIT binary patch")
# The only properties the rule reads: within these bounds they change the look, not what is shown.
# Not a proof for every layout: a bolder weight or a rounder corner can still wrap or clip in a tight box.
# A colour can match the background, and a size or a space can push content out of a clipped box:
# the diff does not show the context, so a model reads those.
_PROPERTIES = ("border-radius", "font-weight")
_RADIUS = re.compile(r"0|(?:\d|[12]\d|3[0-2])px")
_WEIGHT = re.compile(r"[1-9]00|normal|bold")
# A whole declaration on one line: it starts the line or follows `{` or `;`, and `;` or `}` ends it.
_DECLARATION = re.compile(
    rf"(?P<lead>(?:^|[{{;])\s*)(?P<name>{'|'.join(_PROPERTIES)})(?P<colon>\s*:\s*)"
    r"(?P<value>[^;{}!]*[^;{}!\s])(?=\s*(?:!important\s*)?[;}])")
# A comment, a string or an escape can make a line mean something else than it shows.
_DISGUISE = ("/*", "*/", '"', "'", "\\")
REASON = ("Допущено по правилу визуальных правок без модельного ревью: в существующих стилях ({styles}) "
          "изменены только скругление и жирность шрифта, строк {lines} из {limit}. CI зелёный.")


def _cosmetic(name: str, value: str) -> bool:
    if name == "font-weight":
        return bool(_WEIGHT.fullmatch(value))
    parts = value.split()
    return len(parts) <= 4 and all(_RADIUS.fullmatch(part) for part in parts)


def _same_but_values(before: str, after: str) -> bool:
    """Whether only cosmetic values differ, and each differing pair is harmless on both sides."""
    if any(mark in before + after for mark in _DISGUISE):
        return False

    def shape(line: str) -> str:
        return _DECLARATION.sub(lambda found: found["lead"] + found["name"] + found["colon"] + "?", line)

    if shape(before) != shape(after):
        return False
    pairs = zip(_DECLARATION.finditer(before), _DECLARATION.finditer(after), strict=True)
    return all(old["value"] == new["value"] or
               (_cosmetic(old["name"], old["value"]) and _cosmetic(new["name"], new["value"]))
               for old, new in pairs)


def _only_values(body: str) -> int | None:
    """Count of changed lines when every one differs from its old line only in cosmetic values."""
    old: list[str] = []
    new: list[str] = []
    count = 0
    for line in [*body.splitlines()[1:], " "]:
        if line.startswith("-") and not new:
            old.append(line[1:])
        elif line.startswith("+"):
            new.append(line[1:])
        else:
            if len(old) != len(new):
                return None
            for before, after in zip(old, new, strict=True):
                if not _same_but_values(before, after):
                    return None
            count += len(old) + len(new)
            old, new = [], []
            if line.startswith("-"):
                old.append(line[1:])
    return count


def reason(diff: str, changed_files: int) -> str | None:
    """Why the change passes by rule, or None when a model has to read it."""
    files = [text for text in _FILE.split(diff) if text]
    if not files or len(files) != changed_files:
        return None
    styles: list[str] = []
    lines = 0
    for text in files:
        head, _, body = text.partition("\n@@")
        first, *meta = head.splitlines()
        name = _HEADER.match(first)
        if not name or name[1] != name[2] or not body or any(line.startswith(_SHAPE) for line in meta):
            return None
        if not _STYLE.match(name[2]):
            return None
        changed = _only_values(body)
        if changed is None:
            return None
        lines += changed
        styles.append(name[2].rpartition("/")[2])
    if lines > MAX_LINES:
        return None
    return REASON.format(styles=", ".join(styles), lines=lines, limit=MAX_LINES)
