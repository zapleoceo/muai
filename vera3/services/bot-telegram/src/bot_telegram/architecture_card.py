"""A narrow, lossless diagram for the owner's phone. All text is data, never markup."""
from __future__ import annotations

import sys
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont
from vera_shared.office.architecture_report import Finding


def render(finding: Finding) -> bytes:
    page = Image.new("RGB", (920, 2400), "#F1F4F8")
    draw = ImageDraw.Draw(page)
    ink, teal = "#182D43", "#00695F"

    def text(value: str, top: int, size: int, color: str, *, bold: bool = False) -> int:
        name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
        if sys.platform == "win32":
            name = "arialbd.ttf" if bold else "arial.ttf"
        font = ImageFont.truetype(name, size)
        line = ""
        for char in value:
            if draw.textlength(line + char, font=font) > 750:
                split = line.rfind(" ")
                prefix, line = (line[:split], line[split+1:]) if split > 0 else (line, "")
                draw.text((84, top), prefix, font=font, fill=color)
                top += size + 16
            line += char
        draw.text((84, top), line, font=font, fill=color)
        return top + size + 16

    y = text("ОБЗОР  /  " + finding.project, 58, 30, teal, bold=True)
    y = text(finding.title, y+14, 47, ink, bold=True)
    y = text(finding.file, y+8, 30, "#45596C") + 38
    for label, value, color in (("Сейчас", finding.before, ink), ("Предлагается", finding.after, teal)):
        start = y
        y = text(label, y+32, 36, color, bold=True)
        y = text(value, y+12, 42, ink) + 28
        draw.rounded_rectangle((48, start, 872, y), radius=26, outline=color, width=5)
        if label == "Сейчас":
            draw.line((460, y, 460, y+80), fill=teal, width=9)
            draw.polygon([(438, y+60), (482, y+60), (460, y+92)], fill=teal)
            y += 108
    y = text("ПРОЕКТ ИЗМЕНЕНИЯ  /  " + finding.version()[:10], y+36, 28, teal, bold=True)
    if y > page.height:
        raise ValueError("Diagram too tall")
    result = BytesIO()
    page.crop((0, 0, 920, y+44)).save(result, "PNG")
    return result.getvalue()
