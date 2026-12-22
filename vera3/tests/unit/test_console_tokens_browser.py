"""Слой токенов: значения переменных в обеих темах не менялись при переносе в tokens.css.

Таблицы ниже записаны по desk.css и glass.css до переноса. Меняете стиль намеренно,
меняйте и таблицы.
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
    "font": '14px/1.45 -apple-system, BlinkMacSystemFont, '
            '"Segoe UI Variable Text", "Segoe UI", '
            "system-ui, sans-serif",
    "fs-xs": "11px", "fs-s": "12px", "fs-m": "13px", "fs-base": "14px", "fs-l": "16px",
    "fs-xl": "18px",
    "fs-2xl": "20px", "fs-hero": "30px",
    "fw-regular": "400", "fw-medium": "550", "fw-semibold": "620", "fw-bold": "700",
    "lh-tight": "1.24", "lh-base": "1.45", "track-heading": "-.027em",
    "space-1": "4px", "space-2": "8px", "space-3": "12px", "space-4": "16px", "space-5": "24px",
    "space-6": "32px",
    "radius-xs": "6px", "radius-control": "9px", "radius-card": "14px", "radius-window": "20px",
    "radius-widget": "20px", "radius-pill": "999px", "radius": "14px", "radius-s": "9px",
    "border-w": "1px", "target": "36px", "ease": "cubic-bezier(.2,.7,.2,1)",
    "dur-fast": ".13s",
    "backdrop": "#080b1266", "signal-min": "#ffbf49", "signal-max": "#49ce71",
    "signal-close": "#ff746f",
    "z-dock": "5000", "z-popover": "6000", "z-toast": "6500",
}
LIGHT = {
    "desktop": "#e4e8f0", "glow": "#b4c8e2", "ink": "#171921", "muted": "#50545f",
    "text-3": "#606573",
    "bg": "#f5f6f9", "pane": "#edeff4", "surface": "#ffffff", "elevated": "#ffffff",
    "shell": "#f7f8fcd9", "shell-ink": "#191b24", "line": "#15182a1d", "line-strong": "#777f8e",
    "control": "#f3f4f8", "hover": "#e6e9f1", "press": "#dbdfeb", "tint": "#e1ebfd",
    "accent": "#174b9a", "accent-fill": "#1857b8", "on-accent": "#ffffff", "focus": "#145dd4",
    "green": "#12664b", "green-soft": "#def3e8", "red": "#ac2940", "red-soft": "#fbe5e9",
    "serious": "#804811", "warn-soft": "#faebd5",
    "shadow": "0 18px 52px #18263a29, 0 2px 10px #19213215",
    "shadow-front": "0 24px 64px #18263a40, 0 3px 12px #1921321f",
    "shadow-control": "0 1px 3px #151f2c1f",
    "s1": "#275a9e", "s2": "#984820", "s3": "#17725f", "s4": "#885616", "s5": "#a34471",
    "s6": "#36804b", "s7": "#6b4d9a", "s8": "#a13f4e",
    "glass": "#fafbffdb", "glass-window": "#f6f7fbe8", "glass-blur": "blur(24px) saturate(145%)",
    "glass-edge": "#ffffffcc",
    "glass-shine": "inset 0 1px 0 #ffffffcc, inset 0 -1px 0 #1416210a",
    "glass-rail": "#20274406", "glass-card": "#ffffff97", "glass-top": "#ffffff42",
    "glass-lamp": "#cbc1ea", "glass-sky": "#d2e5f6", "glass-track": "#1818280c",
}
DARK = {
    "desktop": "#08090c", "glow": "#1c2637", "ink": "#f4f5f8", "muted": "#c1c4ce",
    "text-3": "#a9aeba",
    "bg": "#131418", "pane": "#101115", "surface": "#1c1d22", "elevated": "#232429",
    "shell": "#111216db", "shell-ink": "#f4f5fa", "line": "#ffffff1c", "line-strong": "#808592",
    "control": "#25262c", "hover": "#2c2e36", "press": "#353740", "tint": "#24364d",
    "accent": "#b9d7ff", "accent-fill": "#abcfff", "on-accent": "#102039", "focus": "#b1d7ff",
    "green": "#81dfb7", "green-soft": "#16352c", "red": "#ff9fa5", "red-soft": "#40252b",
    "serious": "#f6c789", "warn-soft": "#392e21",
    "shadow": "0 10px 34px #0004,0 1px 4px #0004",
    "shadow-front": "0 24px 72px #0008,0 4px 18px #0005",
    "shadow-control": "0 1px 4px #05070b50",
    "s1": "#a6c7f5", "s2": "#efa885", "s3": "#91d8c6", "s4": "#f0c184", "s5": "#ecaacb",
    "s6": "#a4dbad", "s7": "#c6b2f5", "s8": "#eca2ae",
    "glass": "#111216db", "glass-window": "#0d0e12e0", "glass-blur": "blur(24px) saturate(145%)",
    "glass-edge": "#ffffff24",
    "glass-shine": "inset 0 1px 0 #ffffff24, inset 0 -1px 0 #ffffff08",
    "glass-rail": "#00000028", "glass-card": "#ffffff0a", "glass-top": "#ffffff0d",
    "glass-lamp": "#353349", "glass-sky": "#192e37", "glass-track": "#ffffff0d",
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
                "glass": theme["surface"], "glass-window": theme["bg"],
                "glass-card": theme["surface"],
                "glass-blur": "none", "glass-shine": "inset 0 0 transparent",
                "glass-top": "transparent",
            }
            if feature == "prefers-contrast":
                plain |= {"line": theme["line-strong"], "text-3": theme["ink"],
                          "muted": theme["ink"],
                          "separator": theme["line-strong"], "text-2": theme["ink"]}
            assert await page.evaluate(_READ, list(plain)) == plain, f"dark={dark}"
        assert not errors
    finally:
        await page.context.close()
