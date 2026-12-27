"""Значки пунктов бокового меню Пульта квадратные и не сжимаются (ширины 375, 768, 1280 px)."""
import re
from pathlib import Path

from dashboard.console.pages import STATIC_DIR

CSS = Path(STATIC_DIR) / "css" / "apps.css"


def _rule(selector: str) -> dict[str, str]:
    text = CSS.read_text(encoding="utf-8")
    match = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", text)
    assert match, selector
    return dict(part.split(":", 1) for part in match.group(1).split(";") if ":" in part)


def test_item_images_have_equal_fixed_sides_and_do_not_shrink():
    rule = _rule(".section-strip>aside .item img")
    assert rule["width"] == rule["height"] == "20px"
    assert rule["flex"] == "none"


def test_item_svg_icons_do_not_shrink_in_two_line_labels():
    assert _rule(".section-strip>aside .item svg")["flex"] == "none"


def test_header_icon_rule_is_untouched_and_item_rule_comes_after_it():
    text = CSS.read_text(encoding="utf-8")
    assert _rule(".section-strip>aside img")["width"] == "30px"
    assert text.index(".section-strip>aside img{") < text.index(".section-strip>aside .item img{")


def test_no_media_rule_resizes_item_images_unevenly():
    for path in (Path(STATIC_DIR) / "css").glob("*.css"):
        for body in re.findall(r"\.item\s+img\s*\{([^}]*)\}", path.read_text(encoding="utf-8")):
            sides = dict(p.split(":", 1) for p in body.split(";") if ":" in p)
            assert sides.get("width") == sides.get("height"), path
