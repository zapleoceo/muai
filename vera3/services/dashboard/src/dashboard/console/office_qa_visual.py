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
# Outside addresses, generated text, hidden or unclickable controls, and escapes that could disguise them.
_UNSAFE = re.compile(
    r"url\s*\(|@import|https?:|//[\w-]+\.|expression\s*\(|\\|\bcontent\s*:|"
    r"display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)|opacity\s*:\s*0(?![.\d]*[1-9])|"
    r"pointer-events\s*:|clip-path\s*:", re.IGNORECASE)
REASON = ("Допущено по правилу визуальных правок без модельного ревью: изменены только существующие "
          "стили ({styles}), строк {lines} из {limit}, без внешних адресов и скрытия элементов. CI зелёный.")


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
        changed = [line[1:] for line in body.splitlines()[1:] if line.startswith(("+", "-"))]
        added = [line[1:] for line in body.splitlines()[1:] if line.startswith("+")]
        # Added lines are read together: a declaration may be split across them.
        if _UNSAFE.search(" ".join(added)):
            return None
        lines += len(changed)
        styles.append(name[2].rpartition("/")[2])
    if not styles or lines > MAX_LINES:
        return None
    return REASON.format(styles=", ".join(styles), lines=lines, limit=MAX_LINES)
