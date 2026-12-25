"""Fail when an installed package has no pin or another version than its pin."""
from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterable
from importlib.metadata import distributions
from pathlib import Path

INSTALLERS = {"pip", "setuptools", "wheel"}


def _name(raw: str) -> str:
    return re.sub(r"[-_.]+", "-", raw).lower()


def _pins(files: Iterable[Path]) -> dict[str, str]:
    pins: dict[str, str] = {}
    for file in files:
        for raw in file.read_text(encoding="utf-8").splitlines():
            line = raw.partition("#")[0].strip()
            if line.startswith("-c "):
                pins |= _pins([file.parent / line[3:].strip()])
            elif line:
                name, version = line.split("==")
                pins[_name(name)] = version
    return pins


def _installed() -> dict[str, str]:
    # direct_url.json marks our own packages: they are installed from the checkout.
    return {
        _name(dist.metadata["Name"]): dist.version
        for dist in distributions() if dist.read_text("direct_url.json") is None
    }


def _problems(installed: dict[str, str], pins: dict[str, str]) -> list[str]:
    return [
        f"{name}=={version}: " + (f"pinned to {pins[name]}" if name in pins else "no pinned version")
        for name, version in sorted(installed.items())
        if name not in INSTALLERS and pins.get(name) != version
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="+", type=Path)
    problems = _problems(_installed(), _pins(parser.parse_args().files))
    for problem in problems:
        print(f"::error::{problem} (docs/pinned-versions.md)")
    sys.exit(bool(problems))


if __name__ == "__main__":
    main()
