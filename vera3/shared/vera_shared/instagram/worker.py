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
            result = _run(payload["action"], payload["args"])
    except Exception:
        result = {"error": "Instagram runtime unavailable", "state": "error", "linked": False}
    print(json.dumps(result, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
