"""Several devices in one request: is every one of them needed, or will any do.

"или" and "на любом" mean any. "и", "оба", a plain list and unclear wording mean all."""
from __future__ import annotations

import re

from vera_shared.office import device_route as route

_LAPTOP = r"(?:ноутбук\w*|ноут(?:е|ы|а|ов|ах)?)"
_NOUN = rf"(?:{_LAPTOP}|компьютер\w*|устройств\w*|машин\w*|ПК)"  # noqa: RUF001
_MINE = r"(?:(?:мо\w+|наш\w*|из|моих)\s+){0,2}"
_ON_DEVICES = re.compile(rf"\bна\s+(?:\w+\s+){{0,3}}{_NOUN}\s*[:(]?\s*$", re.I)  # noqa: RUF001
_ON_EACH = re.compile(r"\bна\s+(?:обоих|обеих|любом|любой|одном\s+из|каком-нибудь)\s*(?:из\s*)?[:(,]?\s*$", re.I)  # noqa: RUF001
_JOIN = re.compile(rf"\s*(?:,|и\s*/\s*или|и|или|либо|а\s+также|,\s*(?:и|или|либо|а\s+также))\s*"  # noqa: RUF001
                   rf"(?:на\s+)?(?:{_NOUN}\s+)?", re.I)  # noqa: RUF001
_OR = re.compile(r"\b(?:или|либо)\b", re.I)
_AND = re.compile(r"\b(?:и|также)\b", re.I)  # noqa: RUF001
_BOTH_WORD = re.compile(r"\bна\s+(?:обоих|обеих)\b|(?<!на )\bоба\b\s*[:(,—–-]", re.I)  # noqa: RUF001
# The laptops of the directory, when the request does not name them.
_BOTH = re.compile(rf"(?<!на )\bоба\s+{_MINE}{_NOUN}|\bна\s+(?:обоих|обеих|двух)\s+{_MINE}{_NOUN}"  # noqa: RUF001
                   rf"|\bна\s+(?:всех|каждом)\s+{_MINE}{_LAPTOP}|\bboth\s+laptops\b", re.I)  # noqa: RUF001
_ANY_WORD = re.compile(r"\bна\s+(?:любом|любой|одном\s+из|каком-нибудь)\s*(?:из\s*)?[:(,]", re.I)  # noqa: RUF001
_ANY = re.compile(rf"\bна\s+(?:любом|любой|одном\s+из|каком-нибудь)\s+{_MINE}{_LAPTOP}|\b(?:any|either)\s+laptop\b",  # noqa: RUF001
                  re.I)
_ANY_NAMED = re.compile(rf"\bна\s+(?:любом|любой|одном\s+из|каком-нибудь)\s+{_MINE}{_NOUN}", re.I)  # noqa: RUF001


def _listed(sentence: str) -> tuple[set[str], bool]:
    """Names in a list that starts with a place of work, and whether they are alternatives."""
    names, joins, end, inside = set(), [], 0, False
    for match in route._NAME.finditer(sentence):
        before = sentence[max(0, match.start() - route._WINDOW):match.start()]
        joined = inside and bool(_JOIN.fullmatch(sentence, end, match.start()))
        gap, end = sentence[end:match.start()], match.end()
        place = (any(rule.search(before) for rule in (route._PLACE, _ON_DEVICES, _ON_EACH))
                 and not route._NOT_PLACE.search(before) and not route._LATIN_NEXT.match(sentence, end))
        inside = bool((place or joined) and not route._SESSION.match(sentence, end))
        if inside:
            if names:
                joins.append(gap)
            names.add(route._NAMES[match[1].casefold()])
    links = [gap for gap in joins if gap.strip() != ","]
    return names, bool(links) and all(
        _JOIN.fullmatch(gap) and _OR.search(gap) and not _AND.search(gap) for gap in links)


def _group(sentence: str) -> tuple[set[str], bool]:
    names, either = _listed(sentence)
    mentioned = {route._NAMES[match[1].casefold()] for match in route._NAME.finditer(sentence)
                 if not route._SESSION.match(sentence, match.end())}
    both, loose = _BOTH.search(sentence), _ANY.search(sentence)
    if both or _BOTH_WORD.search(sentence) and len(mentioned) > 1:
        return mentioned if len(mentioned) > 1 else set(route._NAMES.values()), False
    if loose or (_ANY_WORD.search(sentence) or _ANY_NAMED.search(sentence)) and len(mentioned) > 1:
        return mentioned if len(mentioned) > 1 else set(route._NAMES.values()), True
    return names, either


def places(*texts: str | None) -> tuple[frozenset[str], bool]:
    """The devices of the request. True: any one of them is enough."""
    groups = [group for text in filter(None, texts) for sentence in route._SENTENCE.split(text)
              if (group := _group(sentence))[0]]
    clear = route.devices(*texts)
    # A single mention stays with device_route, only lists add names here.
    listed = set().union(*(names for names, _ in groups if len(names) > 1))
    names = frozenset(clear | listed)
    # A device required anywhere else in the text turns the choice into an unclear request.
    either = bool(listed) and all(some and found == names for found, some in groups)
    return names, either and clear <= listed
