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

# A session whose subscription surely keeps less than this share after the card does not get it.
QUOTA_FLOOR = 5.0
# How a model suits the brief. It orders the candidates and never leaves one out.
FAMILY, STRONGER, WEAKER, UNKNOWN_MODEL = 0, 1, 2, 3
# What a session lacks: QUOTA_LOW leaves it out, MODEL and QUOTA_UNKNOWN only put it lower.
MODEL, QUOTA_UNKNOWN, QUOTA_LOW = "model", "quota_unknown", "quota_low"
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
    """fit: FAMILY, STRONGER, WEAKER or UNKNOWN_MODEL. quota: the share of the subscription left
    after the card, None unknown. short: see `shortfall`. stops: a low quota is a refusal, only for a
    server executor (`batch_quota.stops`)."""
    fit: int
    quota: float | None
    short: int = 0
    stops: bool = False

    @property
    def ok(self) -> bool:
        """Only a share that is surely below QUOTA_FLOOR leaves a server executor out."""
        return not self.stops or self.quota is None or self.quota >= QUOTA_FLOOR

    @property
    def rank(self) -> tuple[int, int, int]:
        """Lower is better: the model first, of two weaker ones the nearer, then the quota: enough, unknown, low."""
        return self.fit, self.short, 1 if self.quota is None else 2 if self.quota < QUOTA_FLOOR else 0

    @property
    def claim_rank(self) -> tuple[int, int, int]:
        """The order when the executor takes the card itself. The quota of a session never makes it give way."""
        return self.rank if self.stops else (self.fit, self.short, 0)

    @property
    def lack(self) -> tuple[str, ...]:
        found = [MODEL] if self.fit in (WEAKER, UNKNOWN_MODEL) else []
        if self.quota is None:
            found.append(QUOTA_UNKNOWN)
        elif self.quota < QUOTA_FLOOR:
            found.append(QUOTA_LOW)
        return tuple(found)


BEST = (FAMILY, 0, 0)


async def judge(db: Any, ident: str, model: str | None, models: Collection[str],
                card: tuple[str, str]) -> Verdict:
    """One rule for every hand-out of a PM card: the first choice, an offer, a return, a self-pickup.

    The quota is that of `batch_quota.share_left`: fresh, of the whole account, with its cards in
    hand. The model, an unknown quota and an old measurement only put the session lower."""
    from vera_shared.office import batch_quota

    return Verdict(model_fit(model, models), await batch_quota.share_left(db, ident, card),
                   shortfall(model, models), await batch_quota.stops(db, ident))


def lacking(lack: Iterable[str], models: Collection[str]) -> str:
    """The words for what a session lacks, without its name."""
    families = " / ".join(name.title() for name in models)
    words = {MODEL: f"модель ниже {families} или не распознана",
             QUOTA_UNKNOWN: "остаток подписки не подтверждён свежим замером",
             QUOTA_LOW: f"после карточки останется меньше {QUOTA_FLOOR:.0f}% подписки"}
    return ", ".join(words[one] for one in lack if one in words)
