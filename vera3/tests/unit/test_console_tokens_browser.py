"""Слой токенов: значения переменных в обеих темах, контраст пар, цвет рамки браузера.

Таблицы ниже повторяют tokens.css. Меняете стиль намеренно, меняйте и таблицы.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import test_console_browser as shared
from dashboard.console.pages import STATIC_DIR

served = shared.served
chromium = shared.chromium

SCALES = {
    "font": '13px/1.54 -apple-system, BlinkMacSystemFont, '
            '"Segoe UI Variable Text", "Segoe UI", '
            "system-ui, Roboto, sans-serif",
    "fs-xs": "11px", "fs-s": "12px", "fs-m": "13px", "fs-base": "13px", "fs-l": "15px",
    "fs-xl": "22px",
    "fs-2xl": "24px", "fs-hero": "28px",
    "fw-regular": "400", "fw-medium": "500", "fw-semibold": "600", "fw-bold": "700",
    "lh-tight": "1.23", "lh-base": "1.54", "track-heading": "-.02em",
    "space-1": "4px", "space-2": "8px", "space-3": "12px", "space-4": "16px", "space-5": "24px",
    "space-6": "32px",
    "radius-xs": "6px", "radius-control": "6px", "radius-card": "12px", "radius-window": "16px",
    "radius-widget": "22px", "radius-pill": "999px", "radius": "12px", "radius-s": "6px",
    "border-w": "1px", "target": "36px", "ease": "cubic-bezier(.2,.8,.2,1)",
    "dur-fast": ".12s", "dur-base": ".2s",
    "signal-min": "#febc2e", "signal-max": "#28c840", "signal-close": "#ff5f57",
    "z-dock": "5000", "z-popover": "6000", "z-toast": "6500",
}
LIGHT = {
    "desktop": "#001a44", "glow": "#007dc4", "ink": "#1d1d1f", "muted": "#5c5c61",
    "text-3": "#646469", "bg": "#ffffff", "pane": "#ecf5fc", "surface": "#ffffff",
    "elevated": "#f3f9fd", "shell": "#203746b8", "shell-ink": "#f5f5f7",
    "shell-hover": "#ffffff24", "shell-line": "#ffffff24", "line": "#e5e5ea",
    "line-strong": "#85858b", "control": "#f0f0f2", "control-line": "#d1d1d6", "field": "#ffffff",
    "thumb": "#ffffff", "hover": "#e6e6e9", "press": "#dcdce0", "tint": "#e6f0fb",
    "accent": "#0062cc", "accent-fill": "#0069d9", "on-accent": "#ffffff", "focus": "#0069d9",
    "green": "#1b7030", "green-soft": "#e3f6e8", "red": "#c80014", "red-soft": "#ffe8e8",
    "serious": "#a34500", "warn-soft": "#fff1e3", "signal-off": "#d2d2d2", "backdrop": "#00000033",
    "shadow": "0 1px 2px #00000014, 0 10px 30px #0000002e",
    "shadow-front": "0 0 0 .5px #00000040, 0 18px 54px #0000004d",
    "shadow-menu": "0 0 0 .5px #0000001f, 0 11px 34px #0000002e",
    "shadow-dialog": "0 0 0 .5px #0000001f, 0 30px 80px #00000038",
    "shadow-control": "0 0 0 .5px #0000001f, 0 1px 2px #0000001f", "s1": "#0074e0",
    "s2": "#1f8f3f", "s3": "#c25e00", "s4": "#b526c9", "s5": "#e0194a", "s6": "#00808c",
    "s7": "#6155f5", "s8": "#d92b2f", "glass": "#ffffff", "glass-window": "#ffffff",
    "glass-blur": "blur(14px) saturate(112%)", "glass-edge": "#e5e5ea",
    "glass-shine": "inset 0 0 transparent", "glass-rail": "#ecf5fc", "glass-card": "#f5f5f7",
    "glass-top": "transparent", "glass-lamp": "#004b88", "glass-sky": "#00adee",
    "glass-track": "#0000000f",
}
DARK = {
    "desktop": "#001a44", "glow": "#007dc4", "ink": "#f5f5f7", "muted": "#b0c1d1",
    "text-3": "#a3b5c6", "bg": "#1b2d39", "pane": "#112431", "surface": "#1b2d39",
    "elevated": "#152734", "shell": "#203746b8", "shell-ink": "#f5f5f7",
    "shell-hover": "#ffffff24", "shell-line": "#ffffff24", "line": "#34444f",
    "line-strong": "#8294a1", "control": "#293a45", "control-line": "#4d5b65", "field": "#293a45",
    "thumb": "#42525d", "hover": "#2f404b", "press": "#42525d", "tint": "#1f3c57",
    "accent": "#62b0ff", "accent-fill": "#006fdf", "on-accent": "#ffffff", "focus": "#409cff",
    "green": "#4ad968", "green-soft": "#0f2e19", "red": "#ff8a8c", "red-soft": "#3d1416",
    "serious": "#ffa056", "warn-soft": "#3a2410", "signal-off": "#47555f", "backdrop": "#00000073",
    "shadow": "0 1px 2px #0000004d, 0 10px 30px #00000073",
    "shadow-front": "0 0 0 .5px #ffffff1f, 0 30px 80px #0000008c",
    "shadow-menu": "0 0 0 .5px #ffffff1f, 0 11px 34px #00000099",
    "shadow-dialog": "0 0 0 .5px #ffffff1f, 0 30px 80px #00000099",
    "shadow-control": "0 0 0 .5px #ffffff1a, 0 1px 2px #0000001f", "s1": "#4aa8ff",
    "s2": "#30d158", "s3": "#ff9230", "s4": "#e463f5", "s5": "#ff6482", "s6": "#00d2e0",
    "s7": "#929dff", "s8": "#ff6165", "glass": "#1b2d39", "glass-window": "#1b2d39",
    "glass-blur": "blur(14px) saturate(112%)", "glass-edge": "#34444f",
    "glass-shine": "inset 0 0 transparent", "glass-rail": "#112431", "glass-card": "#243541",
    "glass-top": "transparent", "glass-lamp": "#004b88", "glass-sky": "#00adee",
    "glass-track": "#ffffff14",
}
# прежние имена тех же значений: ключ обязан следовать за значением темы
ALIASES = {
    "separator": "line", "raised": "surface", "text": "ink", "text-2": "muted",
    "accent-ink": "on-accent",
    "accent-wash": "tint", "good": "green", "warning": "serious", "critical": "red",
}

_READ = """names => {
  const style = getComputedStyle(document.body);
  return Object.fromEntries(names.map(
    name => [name, style.getPropertyValue("--" + name).replace(/\\s+/g, " ").trim()]));
}"""


def expected(theme: dict[str, str]) -> dict[str, str]:
    return SCALES | theme | {alias: theme[source] for alias, source in ALIASES.items()}


def declared(name: str) -> set[str]:
    text = (Path(STATIC_DIR) / "css" / name).read_text(encoding="utf-8")
    return set(re.findall(r"(?<![\w-])--([\w-]+)\s*:", text))


def test_every_token_is_in_the_table_and_only_in_tokens_css():
    assert set(LIGHT) == set(DARK)
    assert declared("tokens.css") == set(expected(LIGHT))
    assert not declared("glass.css") & set(expected(LIGHT))
    assert not declared("desk.css") & (set(LIGHT) | set(ALIASES))


def _channels(color: str) -> list[int]:
    return [int(color[i:i + 2], 16) for i in range(1, len(color), 2)]


def _luminance(rgb: list[float]) -> float:
    parts = [value / 255 for value in rgb]
    linear = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in parts]
    return .2126 * linear[0] + .7152 * linear[1] + .0722 * linear[2]


def _over(top: str, below: list[float]) -> list[float]:
    """Цвет с прозрачностью поверх непрозрачного."""
    *rgb, alpha = _channels(top) if len(top) == 9 else [*_channels(top), 255]
    return [c * alpha / 255 + b * (1 - alpha / 255) for c, b in zip(rgb, below, strict=True)]


def _contrast(a: list[float], b: list[float]) -> float:
    high, low = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (high + .05) / (low + .05)


SURFACES = ["bg", "pane", "surface", "elevated", "glass-card", "control", "field", "hover", "tint"]
TEXTS = ["ink", "muted", "text-3", "accent", "green", "red", "serious"]
TEXT_PAIRS = [(text, surface) for text in TEXTS for surface in SURFACES] + [
    ("on-accent", "accent-fill"), ("ink", "press"), ("ink", "thumb"),
    ("green", "green-soft"), ("red", "red-soft"), ("serious", "warn-soft"),
]
# рамка поля, кольцо фокуса и цвета графиков: порог для нетекстовых элементов
SHAPE_PAIRS = [(line, surface) for line in ("line-strong", "focus")
               for surface in ("bg", "pane", "elevated", "glass-card", "field")] + [
    (f"s{n}", surface) for n in range(1, 9) for surface in ("surface", "glass-card")]


@pytest.mark.parametrize("theme", [LIGHT, DARK], ids=["light", "dark"])
@pytest.mark.parametrize("pairs, least", [(TEXT_PAIRS, 4.5), (SHAPE_PAIRS, 3)], ids=["text", "shape"])
def test_token_pairs_keep_contrast(theme, pairs, least):
    low = {pair: round(ratio, 2) for pair in pairs
           if (ratio := _contrast(*(_channels(theme[name]) for name in pair))) < least}
    assert not low


@pytest.mark.parametrize("theme", [LIGHT, DARK], ids=["light", "dark"])
def test_bar_and_dock_text_is_readable_over_every_desktop_colour(theme):
    ink = _channels(theme["shell-ink"])
    for spot in ("desktop", "glow", "glass-lamp", "glass-sky"):
        shell = _over(theme["shell"], _channels(theme[spot]))
        assert _contrast(ink, shell) >= 4.5, spot
        assert _contrast(ink, _over(theme["shell-hover"], shell)) >= 4.5, spot


def test_browser_chrome_colour_has_one_source():
    root = Path(STATIC_DIR)
    for script in ("js/appearance.js", "js/shell/bar.js"):
        assert not re.search(r"#[0-9a-fA-F]{6}\b", (root / script).read_text(encoding="utf-8")), script
    # до загрузки стилей браузер берёт цвет из разметки: он обязан совпадать с токеном
    pages = [root / name for name in ("index.html", "login.html", "callback.html")]
    for page in [*pages, root.parent / "direct_login.py"]:
        found = re.findall(r'name="theme-color" content="([^"]+)"', page.read_text(encoding="utf-8"))
        assert found == [DARK["desktop"]], page.name


def test_tokens_load_before_any_other_stylesheet():
    root = Path(STATIC_DIR)
    for page in ("index.html", "login.html", "callback.html"):
        link = r'rel="stylesheet" href="[^"]*?static/css/([\w-]+)\.css"'
        sheets = re.findall(link, (root / page).read_text(encoding="utf-8"))
        assert sheets[:2] == ["tokens", "desk"], page
    # страница прямого входа подключает только desk.css и glass.css
    assert (root / "css" / "desk.css").read_text(encoding="utf-8").startswith('@import "tokens.css";')


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_token_values_in_both_themes(served, chromium, width):
    page, errors = await shared.open_console(chromium, served, width)
    try:
        await page.locator("#dock button").first.wait_for()
        for dark, theme in ((True, DARK), (False, LIGHT)):
            await page.evaluate("dark => document.body.classList.toggle('dark', dark)", dark)
            table = expected(theme)
            assert await page.evaluate(_READ, list(table)) == table, f"dark={dark}"
            if width == 375:
                assert await shared.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
async def test_browser_chrome_colour_follows_the_token(served, chromium):
    page, errors = await shared.open_console(chromium, served, 1280)
    try:
        toggle = page.get_by_role("button", name="Тёмная тема")
        await toggle.wait_for()
        read = "document.querySelector('meta[name=\"theme-color\"]').content"
        assert await page.evaluate(read) == DARK["desktop"]
        # фон обеих тем одинаков, поэтому следование токену видно только на подменённом значении
        await page.evaluate("document.body.style.setProperty('--desktop', '#123456')")
        await toggle.click()
        assert await page.evaluate(read) == "#123456"
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("feature", ["prefers-reduced-transparency", "prefers-contrast"])
async def test_accessibility_overrides_win_over_both_themes(served, chromium, feature):
    page, errors = await shared.open_console(chromium, served, 1280)
    try:
        await page.locator("#dock button").first.wait_for()
        cdp = await page.context.new_cdp_session(page)
        value = "more" if feature == "prefers-contrast" else "reduce"
        media = {"features": [{"name": feature, "value": value}]}
        await cdp.send("Emulation.setEmulatedMedia", media)
        for dark, theme in ((True, DARK), (False, LIGHT)):
            await page.evaluate("dark => document.body.classList.toggle('dark', dark)", dark)
            plain = {
                "shell": "#203746",
                "glass": theme["surface"], "glass-window": theme["bg"],
                "glass-card": theme["glass-card"],
                "glass-blur": "none", "glass-shine": "inset 0 0 transparent",
                "glass-top": "transparent",
            }
            if feature == "prefers-contrast":
                plain |= {"line": theme["line-strong"], "text-3": theme["ink"],
                          "muted": theme["ink"],
                          "control-line": theme["line-strong"], "shell-line": theme["shell-ink"],
                          "separator": theme["line-strong"], "text-2": theme["ink"]}
            assert await page.evaluate(_READ, list(plain)) == plain, f"dark={dark}"
        assert not errors
    finally:
        await page.context.close()
