"""Chromium запускается в этой среде."""
from __future__ import annotations

from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.launch()
    print("Chromium", browser.version)
    browser.close()
