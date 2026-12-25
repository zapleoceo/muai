"""Переключатель OFFICE_DISPATCH: old | shadow | new. Читается при каждом проходе.

`new` (боевые оферы) появится с E4; до того значение `new` — громкий отказ, а не
полурежим."""
from __future__ import annotations

from typing import Literal

from vera_shared import flags

DispatchMode = Literal["old", "shadow"]
ENV = "OFFICE_DISPATCH"


class DispatchModeUnsupported(NotImplementedError):
    """OFFICE_DISPATCH=new до готовности боевых оферов (E4)."""


def dispatch_mode() -> DispatchMode:
    value = flags.mode(ENV)
    if value == "new":
        raise DispatchModeUnsupported(f"{ENV}=new needs live offers (E4); use shadow")
    return value  # type: ignore[return-value]
