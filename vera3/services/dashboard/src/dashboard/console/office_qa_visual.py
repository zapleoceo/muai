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
_DOCS = re.compile(r"^vera3/docs/(?:[\w.-]+/)*[\w.-]+\.md$")
# A new or removed file, a rename, another mode or a binary is not a small edit of the look.
_SHAPE = ("new file mode", "deleted file mode", "old mode", "new mode", "rename ", "copy ",
          "Binary files ", "GIT binary patch")
_NUMBER = r"(?:\d+(?:\.\d+)?|\.\d+)"
_COLOR = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})")
_LENGTH = re.compile(rf"(?P<number>{_NUMBER})(?P<unit>px|rem|em)")
# The only properties the rule reads, with literal values that cannot hide, move away or cover anything.
# A `var()` is not one of them: the diff does not say what it stands for.
_COLORS = ("color", "background-color", "border-color", "outline-color", "text-decoration-color")
_SPACES = ("padding", "padding-top", "padding-right", "padding-bottom", "padding-left", "margin",
           "margin-top", "margin-right", "margin-bottom", "margin-left", "gap", "row-gap", "column-gap",
           "border-radius")
_PROPERTIES = (*_COLORS, *_SPACES, "font-size", "font-weight", "line-height", "letter-spacing")
# A whole declaration on one line: it starts the line or follows `{` or `;`, and `;` or `}` ends it.
_DECLARATION = re.compile(
    rf"(?P<lead>(?:^|[{{;])\s*)(?P<name>{'|'.join(_PROPERTIES)})(?P<colon>\s*:\s*)"
    r"(?P<value>[^;{}!]*[^;{}!\s])(?=\s*(?:!important\s*)?[;}])")
# A comment, a string or an escape can make a line mean something else than it shows.
_DISGUISE = ("/*", "*/", '"', "'", "\\")
REASON = ("Допущено по правилу визуальных правок без модельного ревью: в существующих стилях ({styles}) "
          "изменены только значения цвета, отступов, скругления и шрифта, строк {lines} из {limit}. CI зелёный.")


def _within(value: str, limits: dict[str, tuple[float, float]]) -> bool:
    length = _LENGTH.fullmatch(value)
    if not length or length["unit"] not in limits:
        return False
    low, high = limits[length["unit"]]
    return low <= float(length["number"]) <= high


def _cosmetic(name: str, value: str) -> bool:
    if name in _COLORS:
        return bool(_COLOR.fullmatch(value))
    if name in _SPACES:
        parts = value.split()
        return len(parts) <= 4 and all(
            part == "0" or _within(part, {"px": (0, 64), "rem": (0, 4), "em": (0, 4)})
            for part in parts)
    if name == "font-size":
        return _within(value, {"px": (10, 32), "rem": (0.65, 2), "em": (0.65, 2)})
    if name == "font-weight":
        return bool(re.fullmatch(r"[1-9]00|normal|bold", value))
    if name == "line-height":
        return bool(re.fullmatch(r"1(?:\.\d+)?|2(?:\.0+)?", value)) or _within(value, {"px": (14, 48)})
    return value == "0" or _within(value, {"px": (0, 2), "em": (0, 0.2)})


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
        if _DOCS.match(name[2]):
            continue
        if not _STYLE.match(name[2]):
            return None
        changed = _only_values(body)
        if changed is None:
            return None
        lines += changed
        styles.append(name[2].rpartition("/")[2])
    if not styles or lines > MAX_LINES:
        return None
    return REASON.format(styles=", ".join(styles), lines=lines, limit=MAX_LINES)
