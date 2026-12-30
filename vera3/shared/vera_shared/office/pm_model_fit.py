"""Rank model families and subscription fit for PM work."""
from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from typing import Any

CLASSES = {
    "simple": ("terra", "haiku"),
    "standard": ("sonnet", "sol"),
    "complex": ("astra", "opus"),
}


_ARCHITECTURE = re.compile(
    r"\b(?:архитектур\w*|architect\w*|общесистемн\w*|system[- ]wide|"
    r"един\w* (?:пул|планировщик)\w* (?:ресурс|подписок|слот|квот)\w*|"
    r"(?:unified|shared) (?:resource|subscription|quota) pool)\b", re.IGNORECASE)


def is_architecture(title: str | None, note: str | None) -> bool:
    """Recognise an explicit system-wide change even before the PM brief exists."""
    return bool(_ARCHITECTURE.search(" ".join(f"{title or ''} {note or ''}".split())))


_FAMILY = re.compile(r"(?<![a-z])(terra|sol|astra|haiku|sonnet|opus|fable)(?![a-z])")
# A model ID without a family word, as the session declared it. It ranks as the weakest family
# it may be, so it never claims more than it is.
_BARE = ((re.compile(r"(?<![\w.])gpt-6\.1(?![\w.])"), "terra"),)


def family(model: str) -> str | None:
    """The family a model ID names, also in an unusual spelling: `gpt-6.1-terra`,
    `claude-sonnet-5-5`, `opus`, `Claude Opus 5.6`, `codex-sub/gpt-6.2-sol-high`,
    `claude-fable-5-2`. None: no family, or two of them."""
    found = set(_FAMILY.findall(model.casefold()))
    return found.pop() if len(found) == 1 else None


def _ranked_family(model: str) -> str | None:
    """family, and for a bare ID of _BARE the weakest family it may be."""
    found = family(model)
    if found is None and not _FAMILY.search(model.casefold()):
        found = next((name for pattern, name in _BARE if pattern.search(model.casefold())), None)
    return found

# How a model suits the brief. It orders the candidates and never leaves one out.
FAMILY, STRONGER, WEAKER, UNKNOWN_MODEL = 0, 1, 2, 3
MODEL = "model"
_LEVELS = {name: level for level, names in enumerate(CLASSES.values()) for name in names}
# Fable is no class of a brief. It stands above complex: a stronger reserve for every card.
_LEVELS["fable"] = len(CLASSES)


def model_fit(model: str | None, models: Collection[str]) -> int:
    """FAMILY: a recommended family, STRONGER: a stronger reserve, WEAKER: a weaker one,
    UNKNOWN_MODEL: no family is known. Without a brief every model is FAMILY."""
    levels = [_LEVELS[name] for name in models if name in _LEVELS]
    if not levels:
        return FAMILY
    found = _ranked_family(model) if model else None
    if found is None:
        return UNKNOWN_MODEL
    if found in models:
        return FAMILY
    return STRONGER if _LEVELS[found] > min(levels) else WEAKER


def shortfall(model: str | None, models: Collection[str]) -> int:
    """How many classes a WEAKER model stands below the brief: Haiku is further from Opus than Sonnet. 0 otherwise."""
    if model_fit(model, models) != WEAKER:
        return 0
    return min(_LEVELS[name] for name in models if name in _LEVELS) - _LEVELS[_ranked_family(model or "") or ""]


@dataclass(frozen=True)
class Verdict:
    """Model suitability; quota is retained as an empty display field."""
    fit: int
    quota: float | None = None
    short: int = 0

    @property
    def rank(self) -> tuple[int, int, int]:
        """Lower is better: the model first, then the nearer class."""
        return self.fit, self.short, 0

    @property
    def claim_rank(self) -> tuple[int, int, int]:
        """The order when the executor takes the card itself. The quota of a session never makes it give way."""
        return self.rank

    @property
    def lack(self) -> tuple[str, ...]:
        return (MODEL,) if self.fit in (WEAKER, UNKNOWN_MODEL) else ()


BEST = (FAMILY, 0, 0)


async def judge(db: Any, ident: str, model: str | None, models: Collection[str],
                card: tuple[str, str]) -> Verdict:
    """Rank models without estimating subscription consumption."""
    return Verdict(model_fit(model, models), short=shortfall(model, models))


def lacking(lack: Iterable[str], models: Collection[str]) -> str:
    """The words for what a session lacks, without its name."""
    families = " / ".join(name.title() for name in models)
    words = {MODEL: f"модель ниже {families} или не распознана"}
    return ", ".join(words[one] for one in lack if one in words)
