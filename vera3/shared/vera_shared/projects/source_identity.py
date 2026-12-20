"""Trusted connector identities tied to a project by the owner."""
from collections.abc import Mapping

_SEPAY_ID = "5683180860"
_SEPAY_USERNAME = "autopay_telebot"


def is_sepay_sender(source: str | None, metadata: Mapping[str, object] | None) -> bool:
    """The Telegram sender provisioned by the owner for Veranda's SePay notices."""
    if source != "telegram" or not isinstance(metadata, Mapping):
        return False
    username = str(metadata.get("sender_username") or "").strip().removeprefix("@").casefold()
    return (
        metadata.get("direction") == "received"
        and str(metadata.get("sender_id")) == _SEPAY_ID
        and username == _SEPAY_USERNAME
    )
