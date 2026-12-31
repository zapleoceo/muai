"""Small horizontal charts for explicit figures, without inferring units or data."""
from __future__ import annotations

import math
import re
from html import escape

_WIDTH = 12


def _track(fraction: float, negative: bool) -> str:
    align, color = ("right", "#b54733") if negative else ("left", "#147966")
    fill = ""
    if fraction:
        percent = f"{fraction * 100:.3f}%"
        fill = (f'<table role="presentation" cellpadding="0" cellspacing="0" align="{align}" width="{percent}">'
                f'<tr><td bgcolor="{color}" height="10" style="font-size:1px;line-height:10px">'
                '&nbsp;</td></tr></table>')
    return (f'<td bgcolor="#e8edf1" height="10" align="{align}" style="font-size:1px">'
            f'{fill or "&nbsp;"}</td>')


def _row(label: str, value: float, scale: float, negative: bool, positive: bool) -> str:
    magnitude = abs(value) / scale if value else 0
    left = _track(magnitude if value < 0 else 0, True) if negative else ""
    right = _track(magnitude if value > 0 else 0, False) if positive or not negative else ""
    return (
        f'<tr><th scope="row" width="34%" align="left" style="font-weight:500">{escape(label)}</th>'
        '<td><table role="presentation" aria-hidden="true" cellpadding="0" cellspacing="0" '
        f'width="100%" style="table-layout:fixed"><tr>{left}{right}</tr></table></td>'
        f'<td width="23%" align="right" style="font-variant-numeric:tabular-nums">{value}</td></tr>'
    )


def chart(items: list[tuple[str, float]], *, channel: str, markup: str = "plain") -> str:
    """The bar shows magnitude on a shared scale. Its side of zero indicates the sign."""
    if not items:
        return ""
    for label, value in items:
        if not isinstance(label, str) or not label.strip() or not label.isprintable():
            raise ValueError("Нужна однострочная подпись для каждого значения.")
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("Для диаграммы нужны конечные числа.")

    scale = max(abs(value) for _, value in items)
    negative = any(value < 0 for _, value in items)
    positive = any(value > 0 for _, value in items)
    if markup == "html" and channel in {"email", "dashboard"}:
        rows = "".join(_row(label, value, scale, negative, positive) for label, value in items)
        return ('<table cellpadding="4" cellspacing="0" width="100%" '
                'style="table-layout:fixed;max-width:560px;overflow-wrap:anywhere;'
                f'font:14px/1.4 Arial,sans-serif"><tbody>{rows}</tbody></table>')
    lines = []
    for label, value in items:
        width = max(1, round(abs(value) / scale * _WIDTH)) if value else 0
        bar = "█" * width
        if negative:
            left = (bar if value < 0 else "").rjust(_WIDTH, "·")
            right = (bar if value > 0 else "").ljust(_WIDTH, "·") if positive else ""
            bar = f"{left}│{right}"
        else:
            bar = bar.ljust(_WIDTH, "·")
        if markup == "html" and channel in {"telegram_bot", "telegram_user"}:
            label = escape(label, quote=False)
            bar = f"<code>{bar}</code>"
        elif markup == "markdown":
            if channel in {"telegram_bot", "telegram_user"}:
                if "](" in label:
                    raise ValueError("В подписи диаграммы нельзя размещать ссылки.")
            else:
                label = re.sub(r"([\\\x60*_\[\]()])", r"\\\1", escape(label, quote=False))
        lines.append(f"{label}  {bar}  {value}")
    return "\n".join(lines)
