"""Foreign text for a model: a block whose fresh random label the text cannot close."""
from __future__ import annotations

import secrets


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
