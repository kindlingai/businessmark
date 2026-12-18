#!/usr/bin/env python3
"""Render assets/og/*.html to assets/og/<name>.png at 1200x630 (Open Graph / Twitter card).

  python3 tools/render_og.py            # needs: pip install playwright && playwright install chromium

Maintainer tool. CI does not run it; the PNG is committed and tools/build_site.py copies it into site/.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OG_DIR = ROOT / "assets" / "og"


def main() -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("render_og: pip install playwright && playwright install chromium", file=sys.stderr)
        return 1
    pages = sorted(OG_DIR.glob("*.html"))
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1200, "height": 630}, device_scale_factor=1)
        for html in pages:
            page.goto(html.resolve().as_uri(), wait_until="networkidle")
            page.evaluate("document.fonts.ready")
            page.wait_for_timeout(300)
            out = html.with_suffix(".png")
            page.screenshot(path=str(out), clip={"x": 0, "y": 0, "width": 1200, "height": 630})
            print(out.relative_to(ROOT))
        browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
