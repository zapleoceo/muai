"""Переключатель OFFICE_DISPATCH: old | shadow | new. Читается при каждом проходе.

`new` (боевые оферы) появится с E4; до того значение `new` — громкий отказ, а не
полурежим."""
from __future__ import annotations

import os
from typing import Literal

DispatchMode = Literal["old", "shadow"]
ENV = "OFFICE_DISPATCH"
_KNOWN = ("old", "shadow", "new")


class DispatchModeUnsupported(NotImplementedError):
    """OFFICE_DISPATCH=new до готовности боевых оферов (E4)."""


def dispatch_mode() -> DispatchMode:
    value = (os.environ.get(ENV) or "old").strip().lower() or "old"
    if value not in _KNOWN:
        raise ValueError(f"{ENV} must be one of {', '.join(_KNOWN)}, got {value!r}")
    if value == "new":
        raise DispatchModeUnsupported(f"{ENV}=new needs live offers (E4); use shadow")
    return value  # type: ignore[return-value]
