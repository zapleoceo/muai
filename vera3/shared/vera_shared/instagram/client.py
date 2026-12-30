"""Instagrapi construction adapted from Stepan 2's ig_client factory."""

from __future__ import annotations

import logging
from typing import Any


class OwnerChallenge(RuntimeError):
    pass


def stop_challenge(*_args: object, **_kwargs: object) -> str:
    raise OwnerChallenge("Complete the Instagram check in the Instagram app")


def build(settings: dict | None = None) -> Any:
    from instagrapi import Client

    client = Client()
    client.logger = logging.getLogger("instagram.private")
    client.logger.disabled = True
    client.delay_range = [2, 5]
    if settings:
        client.set_settings(settings)
    client.challenge_code_handler = stop_challenge
    client.challenge_resolve = stop_challenge
    return client
