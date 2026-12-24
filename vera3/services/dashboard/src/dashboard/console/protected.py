"""Guard configuration for connected services is separate from Office tasks."""
from __future__ import annotations

PROTECTED = ("sim", "sniff", "veranda", "сим", "сниф", "веранд")
GUARD_REFUSED = "Правила подключённых проектов доступны только для просмотра"


def is_protected_guard(key: str) -> bool:
    return key.casefold().startswith(PROTECTED)
