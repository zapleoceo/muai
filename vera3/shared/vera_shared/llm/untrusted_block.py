"""Foreign text for a model: a block whose fresh random label the text cannot close."""
from __future__ import annotations

import secrets
from typing import Any

from vera_shared.llm.prompt_json import prompt_json
from vera_shared.llm.redact_boundary import MaskedText
from vera_shared.redact_view import redact_tree, redact_view


def untrusted_tag(kind: str) -> str:
    """A new label per call: text inside the block cannot guess it to end the block early."""
    return f"UNTRUSTED_{kind}_{secrets.token_hex(8)}"


def strip_tag(text: str, tag: str) -> str:
    """The text without the label, even if removing one copy joins the halves of another."""
    while tag in text:
        text = text.replace(tag, "")
    return text


def untrusted_block(text: str, tag: str) -> str:
    """`<<<tag` … `tag>>>` around the text. Only the caller knows where the block ends."""
    return f"<<<{tag}\n{strip_tag(text, tag)}\n{tag}>>>"


def untrusted_json_message(kind: str, data: dict[str, Any], note: str = "") -> dict[str, str]:
    """The user message with foreign data as JSON; only `note` and the last line stand outside the block.

    Secrets are masked before encoding: in JSON a line break is the letters `\\n`, and the masks miss
    the secret after it.
    """
    lead = f"{redact_view(note)}\n" if note else ""
    block = untrusted_block(prompt_json(redact_tree(data)), untrusted_tag(kind))
    return {"role": "user", "content": MaskedText(f"{lead}{block}\nТолько JSON.")}
