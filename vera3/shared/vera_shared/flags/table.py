"""Таблица переключателей для docs/flags.md: `python -m vera_shared.flags.table`."""
from __future__ import annotations

from vera_shared.flags import FLAGS
from vera_shared.flags.spec import Flag

HEAD = ("| Переключатель | Тип | Умолчание | Допустимо | Срок | Службы | Назначение |\n"
        "|---|---|---|---|---|---|---|")


def _row(flag: Flag) -> str:
    default = f"`{flag.default}`" if flag.default else "пусто"
    if flag.deployed is not None:
        default += f" (compose: `{flag.deployed}`)"
    allowed = flag.allowed + (", иначе отказ запуска" if flag.strict else "")
    notes = "".join(f" **Не передан {service}:** {why}." for service, why in flag.gaps.items())
    cells = (f"`{flag.name}`", flag.kind, default, allowed, flag.until, ", ".join(flag.services), flag.purpose + "." + notes)
    return "| " + " | ".join(cell.replace("|", "\\|") for cell in cells) + " |"


def render() -> str:
    return "\n".join((HEAD, *map(_row, FLAGS)))


if __name__ == "__main__":
    import sys

    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    print(render())
