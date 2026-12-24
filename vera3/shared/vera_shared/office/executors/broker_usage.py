"""What one Broker run spent, summed over its `usage` events, in the form `save_receipt` takes."""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from vera_shared.llm.usage_receipts import whole_input

_COUNTS = (("input_tokens", "tokens_in"), ("output_tokens", "tokens_out"),
           ("cache_read_tokens", "cache_read_tokens"), ("cache_write_tokens", "cache_write_tokens"))
_NAMES = (("model", "model_served"), ("account_id", "key_label"))


def _name(value: Any) -> str | None:
    """A model or a short login label. An address or free text is not one."""
    return value if isinstance(value, str) and re.fullmatch(r"[\w./:+-]{1,64}", value) else None


def add_usage(total: dict[str, Any], event: Mapping[str, Any], provider: str | None = None) -> None:
    """The input of every event is stored with its cache, `input_min` marks a sum with a part that was not reported.

    A model or an account is kept only if every event names the same one."""
    first = not total
    counts = {target: value for key, target in _COUNTS
              if type(value := event.get(key)) is int and value >= 0}
    if "tokens_in" in counts:
        meter = {"cache": counts.get("cache_read_tokens"), "cache_write": counts.get("cache_write_tokens"),
                 **({"cache_in_input": event["cache_in_input"]} if "cache_in_input" in event else {})}
        counts["tokens_in"], short = whole_input(counts["tokens_in"], provider, meter)
        if short:
            total["input_min"] = 1
    if not {"tokens_in", "tokens_out"} <= counts.keys():
        total["input_min"] = 1
    for target, value in counts.items():
        total[target] = total.get(target, 0) + value
    for key, target in _NAMES:
        if key in event or target in total:
            named = _name(event.get(key))
            total[target] = named if first or total.get(target) == named else None
