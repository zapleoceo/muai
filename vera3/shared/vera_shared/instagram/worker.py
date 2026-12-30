"""One operation in an isolated dependency runtime; stdout contains only the result."""

from __future__ import annotations

import json
import sys
from contextlib import redirect_stdout

from vera_shared.instagram.service import _run


def main() -> None:
    payload = json.load(sys.stdin)
    try:
        with redirect_stdout(sys.stderr):
            result, session = _run(payload["action"], payload["args"], payload["session"])
    except Exception:
        result = {"error": "Instagram runtime unavailable", "state": "error", "linked": False}
        session = None
    print(json.dumps({"result": result, "session": session}, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
