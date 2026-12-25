"""Text that leaves Office with a pushed branch: the commit message, PR title and PR body.

The target repository may be public. Card titles, next actions and notes never go there, and a
card id goes there only when Office generated it: agents choose ids freely, so any other id may
name a person or a private matter and is replaced by a short digest.
"""
from __future__ import annotations

import hashlib
import re

_GENERATED_ID = re.compile(r"(?:vb-)?[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
                           r"|vera-inbox-[1-9][0-9]{0,18}")


def public_ref(task_id: str) -> str:
    if _GENERATED_ID.fullmatch(task_id):
        return task_id
    return f"ref-{hashlib.sha256(task_id.encode()).hexdigest()[:12]}"


def publish_message(task_id: str) -> str:
    return f"office {public_ref(task_id)}"


def pull_request_body(task_id: str, notice: str | None = None, replaces: int | None = None) -> str:
    """notice is one of the fixed lines of broker_instructions.py, never card or broker text.

    The reviewer is not named: the repository may be public, and the release owner
    (broker_release.release_owner) already receives the request in Office."""
    body = (f"Офис: карточка `{public_ref(task_id)}`. Ветку подготовил серверный исполнитель "
            "брокера; нужна проверка перед слиянием.")
    if replaces is not None:
        body += f" Это доработка #{replaces}."
    return f"**{notice}.**\n\n{body}" if notice else body
