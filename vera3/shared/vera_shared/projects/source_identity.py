"""Trusted connector identities tied to a project by the owner."""
import os
import re
from collections.abc import Mapping

_SEPAY_ID = "5683180860"
_SEPAY_USERNAME = "autopay_telebot"

# The whole From header must be this one address: a display name or a lookalike domain is not enough.
GITHUB_NOTIFICATION_SENDER = re.compile(
    r'(?:notifications@github\.com|(?:[^<>,\r\n"]*|"[^"\r\n]*"\s*)<\s*notifications@github\.com\s*>)',
    re.I)
# GitHub writes the repository first; replies in a thread add "Re: ".
_GITHUB_SUBJECT_REPO = re.compile(r"(?:Re: )?\[([A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100})\] ")


def is_github_notification(source: str | None, metadata: Mapping[str, object] | None) -> bool:
    if source != "gmail" or not isinstance(metadata, Mapping):
        return False
    return bool(GITHUB_NOTIFICATION_SENDER.fullmatch(str(metadata.get("from") or "").strip()))


def github_subject_repo(metadata: Mapping[str, object]) -> str | None:
    """`owner/repo` from the subject prefix; meaningful only for a GitHub notification."""
    match = _GITHUB_SUBJECT_REPO.match(str(metadata.get("subject") or "").strip())
    return match[1] if match else None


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


# Keep the Gmail plus tag. The alias can be a recipient of a different mailbox.
VERANDA_MAIL_FIELDS = ("to", "from", "cc", "delivered_to")


def veranda_mail_pattern() -> str:
    """Portable Python/Postgres address regex. An unset mailbox never matches."""
    address = os.getenv("VERANDA_PAYMENT_MAILBOX", "").strip().casefold()
    if not re.fullmatch(r"[a-z0-9._+-]+@[a-z0-9.-]+", address):
        return r"a^"
    literal = address.replace(".", "[.]").replace("+", "[+]")
    return rf"(^|[<,;\s]){literal}($|[>,;\s])"


def is_veranda_mail(source: str | None, account: str | None, metadata: Mapping[str, object] | None) -> bool:
    """Match only address headers and the mailbox, never subject or free text."""
    if source != "gmail":
        return False
    meta = metadata if isinstance(metadata, Mapping) else {}
    pattern = veranda_mail_pattern()
    return any(
        isinstance(value, str) and re.search(pattern, value.casefold())
        for value in (account, *(meta.get(key) for key in VERANDA_MAIL_FIELDS))
    )


def sepay_sender_sql(alias: str) -> str:
    """Same sender contract as is_sepay_sender for PostgreSQL and SQLite."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", alias):
        raise ValueError("invalid table alias")
    meta = f"{alias}.metadata"
    return (f"({alias}.source = 'telegram' AND {meta}->>'direction' = 'received'"
            f" AND CAST({meta}->>'sender_id' AS TEXT) = '{_SEPAY_ID}'"
            f" AND lower(trim({meta}->>'sender_username')) IN ('{_SEPAY_USERNAME}', '@{_SEPAY_USERNAME}'))")


def veranda_mail_sql(alias: str) -> str:
    """PostgreSQL predicate for an events table alias. Use only static identifiers."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", alias):
        raise ValueError("invalid table alias")
    fields = [f"{alias}.account", *(f"{alias}.metadata->>'{key}'" for key in VERANDA_MAIL_FIELDS)]
    checks = " OR ".join(f"lower(coalesce({field}, '')) ~ :veranda_mail_pattern" for field in fields)
    return f"({alias}.source = 'gmail' AND ({checks}))"
