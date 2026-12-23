"""Тема служебных страниц: один тёмный стиль без внешнего CSS-фреймворка.

Токены и компоненты наши (`css_base`, `css_controls`). Стили и скрипт отдаются
статикой с хэшем в адресе (`assets_routes`) и кэшируются навсегда.
"""
from __future__ import annotations

import hashlib

from dashboard.ui.css_base import BASE_CSS, NAV_CSS, TOKENS_CSS
from dashboard.ui.css_controls import CONTROLS_CSS
from dashboard.ui.js_core import UI_JS

VERA_CSS = TOKENS_CSS + BASE_CSS + NAV_CSS + CONTROLS_CSS

# Версия в адресе: смена стилей или скрипта даёт новый URL, а старый кэш не мешает.
ASSET_VERSION = hashlib.sha256((VERA_CSS + UI_JS).encode()).hexdigest()[:10]
CSS_URL = f"/ui/vera.css?v={ASSET_VERSION}"
JS_URL = f"/ui/vera.js?v={ASSET_VERSION}"
