"""HTML-страницы пульта: оболочка приложения, вход и приём кода."""
from __future__ import annotations

import re
from functools import cache
from hashlib import sha256
from html import escape
from pathlib import Path

from dashboard.console.library import has_icons

STATIC_DIR = Path(__file__).parent / "static"


START_CSS = "css/start.css"  # собирается из списка в index.html, на диске такого файла нет
_SHEET = re.compile(r'<link rel="stylesheet" href="static/(css/[^"]+)">\n?')
_NESTED = re.compile(r"""^\s*@import\s+(?:url\()?["']([^"']+)["']\)?\s*;""", re.MULTILINE)


def _sheet(path: Path) -> str:
    """Стиль вместе с вложенными `@import`: внутри общего файла браузер их не читает. BOM испортил бы первое правило."""
    return _NESTED.sub(lambda found: _sheet(path.parent / found[1]), path.read_text(encoding="utf-8-sig"))


@cache
def start_styles() -> str:
    """Стили стартового экрана одним файлом в порядке `index.html`. Лежит рядом с ними, поэтому `url()` те же."""
    names = _SHEET.findall((STATIC_DIR / "index.html").read_text(encoding="utf-8"))
    return "\n".join(_sheet(STATIC_DIR / name) for name in names)


def _fingerprint() -> str:
    """Отпечаток всех файлов статики и собранного стиля: одинаков у всех копий сборки и меняется с любым файлом."""
    total = sha256(start_styles().encode())
    for path in sorted(p for p in STATIC_DIR.rglob("*") if p.is_file()):
        total.update(f"{path.relative_to(STATIC_DIR).as_posix()}:{sha256(path.read_bytes()).hexdigest()}\n".encode())
    return total.hexdigest()[:12]


STATIC_VERSION = _fingerprint()
# Только статические импорты: разделы, которые грузятся по `import(...)`, до открытия не нужны.
_IMPORT = re.compile(r"""^\s*(?:import|export)\b(?:[^"'();]*?\bfrom)?\s*["'](\.{1,2}/[^"']+)["']""", re.MULTILINE)

SECURITY_HEADERS = {
    "Content-Security-Policy": ("default-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
                                "connect-src 'self' https://aib.zapleo.com/dashboard/usage; "
                                "form-action 'self'"),
    "X-Content-Type-Options": "nosniff",
}


@cache
def start_modules() -> tuple[str, ...]:
    """Все модули, без которых стол не запустится: браузер просит их сразу, а не волнами по мере разбора."""
    found = [STATIC_DIR / "js" / "main.js"]
    for path in found:
        links = (path.parent.joinpath(link).resolve() for link in _IMPORT.findall(path.read_text(encoding="utf-8")))
        found += [link for link in dict.fromkeys(links) if link not in found]
    return tuple(path.relative_to(STATIC_DIR).as_posix() for path in found)


def static_page(name: str) -> str:
    """HTML со ссылками на статику этой сборки. Относительные import в модулях наследуют версию из адреса."""
    return (STATIC_DIR / name).read_text(encoding="utf-8").replace("static/", f"static/{STATIC_VERSION}/")


def shell_page() -> str:
    """`data-icons` разрешает брать значки из библиотеки: без папки браузер её не запрашивает."""
    preload = "".join(f'<link rel="modulepreload" href="static/{STATIC_VERSION}/{name}">\n' for name in start_modules())
    styles = f'<link rel="stylesheet" href="static/{STATIC_VERSION}/{START_CSS}">\n'
    page = _SHEET.sub("", (STATIC_DIR / "index.html").read_text(encoding="utf-8")).replace("static/", f"static/{STATIC_VERSION}/")
    page = page.replace('<script type="module"', styles + preload + '<script type="module"', 1)
    return page.replace('<body class="dark">', '<body class="dark" data-icons>') if has_icons() else page


def login_page() -> str:
    return static_page("login.html")


def callback_page() -> str:
    return static_page("callback.html")


def refused_page(text: str, root: str = "../") -> str:
    """Почему вход не принят и кнопка на страницу входа; root — путь от адреса страницы до корня пульта."""
    return static_page("refused.html").replace("__ROOT__", root).replace("__TEXT__", escape(text))
