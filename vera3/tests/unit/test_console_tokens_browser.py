"""Слой токенов: значения переменных в обеих темах, контраст пар, цвет рамки браузера.

Таблицы ниже повторяют tokens.css. Меняете стиль намеренно, меняйте и таблицы.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import test_console_browser as shared
import test_console_server_load as load
from dashboard.console.pages import STATIC_DIR

served = shared.served
chromium = shared.chromium
load_snapshot = load.snapshot

SCALES = {
    "fs-input": "16px", "font-mono": "ui-monospace, Consolas, monospace",
    "font": (
        '14px/1.43 -apple-system, BlinkMacSystemFont, "Inter Variable", system-'
        'ui, "Segoe UI", Roboto, sans-serif'),
    "fs-xs": "11px", "fs-s": "12px", "fs-m": "13px", "fs-base": "14px", "fs-l": "15px",
    "fs-xl": "22px", "fs-2xl": "24px", "fs-hero": "28px", "fw-regular": "400", "fw-medium": "500",
    "fw-semibold": "600", "fw-bold": "700", "lh-tight": "1.27", "lh-base": "1.43",
    "track-heading": "-.01em", "space-1": "4px", "space-2": "8px", "space-3": "12px",
    "space-4": "16px", "space-5": "24px", "space-6": "32px", "radius-xs": "6px",
    "radius-control": "6px", "radius-card": "12px", "radius-window": "16px",
    "radius-toast": "16px", "radius-widget": "20px", "radius-shell-surface": "26px",
    "radius-dock": "22px", "radius-pill": "999px",
    "border-w": "1px", "target": "24px", "row": "32px", "ease": "cubic-bezier(.2,.8,.3,1)",
    "ease-lift": "cubic-bezier(.3,1.15,.5,1)", "dur-fast": ".12s", "dur-base": ".16s",
    "dur-lift": ".2s", "signal-min": "#febc2e", "signal-max": "#28c840", "signal-close": "#ff5f57",
    "z-dock": "5000", "z-popover": "6000", "z-toast": "6500", "radius": "12px", "radius-s": "6px",
    "shell-blur": "blur(24px)",
}
LIGHT = {
    "desktop": "#001a44", "glow": "#007dc4", "ink": "#1d1d1f", "muted": "#48484d",
    "text-3": "#4a4a4f", "bg": "#f6f6f8", "pane": "#00000009", "surface": "#ffffffb8",
    "elevated": "#ffffff", "shell": "#00000047", "shell-ink": "#f5f5f7",
    "shell-hover": "#ffffff38", "shell-line": "#ffffff47", "dock": "#ffffff29",
    "line": "#00000014", "line-strong": "#66666c", "control": "#0000000d",
    "control-line": "#0000002e", "field": "#ffffffb8", "thumb": "#ffffff", "hover": "#0000000b",
    "press": "#0000001a", "tint": "#007dc41a", "accent": "#004f82", "accent-fill": "#007ac0",
    "on-accent": "#ffffff", "focus": "#006aa8", "green": "#145525", "green-soft": "#e3f6e8",
    "red": "#a0000f", "red-soft": "#ffe8e8", "serious": "#7d3500", "warn-soft": "#fff1e3",
    "signal-off": "#1d1d1f33", "backdrop": "#00000033", "shadow": "0 12px 32px #0000003d",
    "shadow-widget": "0 1px 2px #00000014, 0 10px 30px #0000002e",
    "shadow-front": "0 0 0 .5px #00000040, 0 18px 54px #0000004d",
    "shadow-menu": "0 0 0 .5px #0000001f, 0 11px 34px #0000002e",
    "shadow-dialog": "0 0 0 .5px #0000001f, 0 30px 80px #00000038",
    "shadow-control": "0 0 0 .5px #0000000f, 0 1px 3px #0000001f", "s1": "#0066c2",
    "s2": "#187233", "s3": "#a34e00", "s4": "#a81fbd", "s4-text": "#7a1289", "s5": "#cf0f40", "s6": "#00717b",
    "s7": "#5548e8", "s8": "#c9202a", "glass": "#ffffffc7", "glass-window": "#f6f6f8cc",
    "glass-menu": "#ffffffd1", "glass-dialog": "#fffffff0", "glass-edge": "#00000014",
    "glass-shine": "inset 0 0 transparent", "glass-rail": "#00000009", "glass-card": "#ffffffb8",
    "glass-top": "transparent", "glass-lamp": "#004b88", "glass-sky": "#00adee",
    "glass-track": "#0000000d", "nav-active": "#00000017",
}
DARK = {
    "desktop": "#001a44", "glow": "#007dc4", "ink": "#f5f5f7", "muted": "#c0c0c6",
    "text-3": "#bcbcc2", "bg": "#1e1e22", "pane": "#ffffff0a", "surface": "#ffffff0f",
    "elevated": "#2c2c2e", "shell": "#00000047", "shell-ink": "#f5f5f7",
    "shell-hover": "#ffffff38", "shell-line": "#ffffff47", "dock": "#ffffff29",
    "line": "#ffffff1a", "line-strong": "#98989f", "control": "#ffffff12",
    "control-line": "#ffffff33", "field": "#ffffff0f", "thumb": "#ffffff24", "hover": "#ffffff12",
    "press": "#ffffff24", "tint": "#0a8fd82e", "accent": "#7accf8", "accent-fill": "#007ac0",
    "on-accent": "#ffffff", "focus": "#409cff", "green": "#5ee07a", "green-soft": "#0f2e19",
    "red": "#ffa3a5", "red-soft": "#3d1416", "serious": "#ffb176", "warn-soft": "#3a2410",
    "signal-off": "#f5f5f733", "backdrop": "#00000073", "shadow": "0 12px 32px #0000006b",
    "shadow-widget": ("inset 0 1px #ffffff2e, inset 0 0 0 .5px #ffffff24, "
                      "0 1px 2px #0000004d, 0 10px 30px #00000073"),
    "shadow-front": "0 0 0 .5px #ffffff1f, 0 30px 80px #0000008c",
    "shadow-menu": "0 0 0 .5px #ffffff1f, 0 11px 34px #00000099",
    "shadow-dialog": "0 0 0 .5px #ffffff1f, 0 30px 80px #00000099",
    "shadow-control": "0 0 0 .5px #ffffff1a, 0 1px 3px #0000004d", "s1": "#4aa8ff",
    "s2": "#30d158", "s3": "#ff9230", "s4": "#e463f5", "s4-text": "#e463f5", "s5": "#ff6482", "s6": "#00d2e0",
    "s7": "#929dff", "s8": "#ff6165", "glass": "#1c1c1ec7", "glass-window": "#1e1e22cc",
    "glass-menu": "#1c1c1ed1", "glass-dialog": "#1c1c1ef0", "glass-edge": "#ffffff1a",
    "glass-shine": "inset 0 0 transparent", "glass-rail": "#ffffff0a", "glass-card": "#ffffff0f",
    "glass-top": "transparent", "glass-lamp": "#004b88", "glass-sky": "#00adee",
    "glass-track": "#ffffff12", "nav-active": "#ffffff21",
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


def expected(theme: dict[str, str], width: int = 1280) -> dict[str, str]:
    frost = "20px" if width >= 768 else "10px"
    blur = {"frost": frost, "glass-blur": f"blur({frost}) saturate(1.8)"}
    return SCALES | theme | blur | {alias: theme[source] for alias, source in ALIASES.items()}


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


def _saturated(rgb: list[float], amount: float = 1.8) -> list[float]:
    grey = .213 * rgb[0] + .715 * rgb[1] + .072 * rgb[2]
    return [min(255, max(0, grey + (c - grey) * amount)) for c in rgb]


# самые тёмные и самые яркие места обоев; под светлое окно попадает и белое
WALLPAPER = ("desktop", "glow", "glass-lamp", "glass-sky")
MATERIALS = ["glass-window", "glass", "glass-dialog", "bg", "elevated"]
TINTS = ["pane", "surface", "glass-card", "control", "field", "hover", "tint"]
TEXTS = ["ink", "muted", "text-3", "accent", "green", "red", "serious"]


def _grounds(theme: dict[str, str]) -> list[tuple[str, list[float]]]:
    """Все фоны под текстом: материал над каждым местом обоев, сам и с подкраской."""
    behind = [theme[name] for name in WALLPAPER]
    behind += ["#ffffff"] if theme is LIGHT else []
    found = []
    for material in MATERIALS:
        for spot in behind:
            # виджет рабочего стола (`glass`) не размывает фон, поэтому и насыщенность не меняет
            colour = _channels(spot)
            base = _over(theme[material], colour if material == "glass" else _saturated(colour))
            found.append((f"{material} / {spot}", base))
            found += [(f"{tint} / {material} / {spot}", _over(theme[tint], base)) for tint in TINTS]
    return found


@pytest.mark.parametrize("theme", [LIGHT, DARK], ids=["light", "dark"])
def test_text_is_readable_on_translucent_materials(theme):
    low = {(text, ground): round(ratio, 2) for ground, colour in _grounds(theme) for text in TEXTS
           if (ratio := _contrast(_channels(theme[text]), colour)) < 4.5}
    assert not low


@pytest.mark.parametrize("theme", [LIGHT, DARK], ids=["light", "dark"])
def test_shapes_are_visible_on_translucent_materials(theme):
    names = ["line-strong", "focus", *(f"s{n}" for n in range(1, 9))]
    low = {(name, ground): round(ratio, 2) for ground, colour in _grounds(theme) for name in names
           if (ratio := _contrast(_channels(theme[name]), colour)) < 3}
    assert not low


@pytest.mark.parametrize("theme", [LIGHT, DARK], ids=["light", "dark"])
def test_solid_pairs_keep_contrast(theme):
    for text, surface in (("on-accent", "accent-fill"), ("green", "green-soft"), ("red", "red-soft"),
                          ("serious", "warn-soft")):
        assert _contrast(_channels(theme[text]), _channels(theme[surface])) >= 4.5, text


def test_bar_and_phone_dock_text_is_readable_over_the_desktop():
    ink = _channels(DARK["shell-ink"])
    # полоса лежит у верхнего края: небесное пятно обоев внизу справа под неё не попадает
    for spot in ("desktop", "glow", "glass-lamp"):
        shell = _over(DARK["shell"], _channels(DARK[spot]))
        assert _contrast(ink, shell) >= 4.5, spot
    # док на узком экране: под плитками подписи, а снизу может оказаться белый виджет
    assert _contrast(ink, _over("#00000094", [255, 255, 255])) >= 4.5


def test_browser_chrome_colour_has_one_source():
    root = Path(STATIC_DIR)
    for script in ("js/appearance.js", "js/shell/bar.js"):
        assert not re.search(r"#[0-9a-fA-F]{6}\b", (root / script).read_text(encoding="utf-8")), script
    # до загрузки стилей браузер берёт цвет из разметки: он обязан совпадать с токеном
    pages = [root / name for name in ("index.html", "login.html", "callback.html", "refused.html")]
    for page in [*pages, root.parent / "direct_login.py"]:
        found = re.findall(r'name="theme-color" content="([^"]+)"', page.read_text(encoding="utf-8"))
        assert found == [DARK["desktop"]], page.name


def test_tokens_load_before_any_other_stylesheet():
    root = Path(STATIC_DIR)
    for page in ("index.html", "login.html", "callback.html", "refused.html"):
        link = r'rel="stylesheet" href="[^"]*?static/(?:\w+/)?css/([\w-]+)\.css"'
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
            table = expected(theme, width)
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
                "shell": "#001a44", "dock": "#001a44",
                "glass": theme["bg"], "glass-window": theme["bg"],
                "glass-menu": theme["elevated"], "glass-dialog": theme["elevated"],
                "glass-blur": "none", "shell-blur": "none",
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


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
@pytest.mark.usefixtures("load_snapshot")
async def test_widget_and_dock_materials_preserve_layout_and_solid_modes(served, chromium, width):
    page, errors = await shared.open_console(chromium, served, width, "")
    widgets = page.locator(".desktop :is(.server-load,.desk-metrics,.desk-sla)")
    dock = page.locator("#dock")
    try:
        await page.locator(".desk-metrics").scroll_into_view_if_needed()  # нагрузка читается, когда низ стола на экране
        for widget in (".server-load", ".desk-metrics", ".desk-sla"):
            await page.locator(widget).wait_for()
        cdp = await page.context.new_cdp_session(page)
        for dark, theme, color, alpha in ((False, LIGHT, "255, 255, 255", 0.899972),
                                          (True, DARK, "17, 36, 49", 0.748)):
            await page.evaluate("dark => document.body.classList.toggle('dark', dark)", dark)
            styles = await widgets.evaluate_all("""widgets => widgets.map(el => {
              const css = getComputedStyle(el);
              const geometry = () => [el.clientWidth, el.clientHeight, el.offsetWidth, el.offsetHeight];
              const normal = [css.backgroundColor, css.borderTopColor, css.borderTopWidth, css.backdropFilter];
              const after = geometry();
              el.style.backgroundColor = 'var(--glass)';
              el.style.borderColor = 'var(--line)';
              const before = geometry();
              el.style.removeProperty('background-color');
              el.style.removeProperty('border-color');
              return [normal, before, after];
            })""")
            assert len(styles) == 3
            for (material, edge, border, blur), before, after in styles:
                assert material.startswith(f"rgba({color}, ")
                assert float(material.rsplit(", ", 1)[1][:-1]) == pytest.approx(alpha, abs=0.003)
                assert (edge, border, blur) == ("rgba(0, 0, 0, 0)", "1px", "none")
                assert before == after
            assert await page.evaluate(_READ, ["glass"]) == {"glass": theme["glass"]}
            dock_normal = "rgba(0, 0, 0, 0.58)" if width == 375 else "rgba(255, 255, 255, 0.16)"
            assert await dock.evaluate("el => getComputedStyle(el).backgroundColor") == dock_normal
            for feature, value in (("prefers-reduced-transparency", "reduce"),
                                   ("prefers-contrast", "more"), ("forced-colors", "active")):
                await cdp.send("Emulation.setEmulatedMedia", {"features": [{"name": feature, "value": value}]})
                assert await page.evaluate("feature => matchMedia(feature).matches", f"({feature}: {value})")
                solid = await widgets.evaluate_all("""widgets => widgets.map(el => {
                  const css = getComputedStyle(el);
                  return [css.backgroundColor, css.borderTopColor, css.borderTopWidth];
                })""")
                assert all(fill.startswith("rgb(") and edge != "rgba(0, 0, 0, 0)" and border == "1px"
                           for fill, edge, border in solid)
                dock_style = await dock.evaluate("""el => {
                  const css = getComputedStyle(el);
                  return [css.backgroundColor, css.backdropFilter];
                }""")
                assert dock_style[1] == "none"
                if feature == "forced-colors":
                    assert dock_style[0].startswith("rgb(")
                else:
                    assert dock_style[0] == "rgb(0, 26, 68)"
                await cdp.send("Emulation.setEmulatedMedia", {"features": []})
        assert not errors
    finally:
        await page.context.close()
