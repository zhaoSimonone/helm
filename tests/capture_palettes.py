#!/usr/bin/env python3
"""Capture screenshots of Helm's selectable palettes (read-only; no POSTs)."""
from __future__ import annotations
import glob, json, os
from playwright.sync_api import sync_playwright

BASE = os.environ.get("HELM_TEST_URL", "http://127.0.0.1:8765")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHOT_DIR = os.path.join(ROOT, "data", "screenshots")
os.makedirs(SHOT_DIR, exist_ok=True)

WARM = ["amber", "terracotta", "mocha", "coral"]


def find_chrome() -> str:
    cache_root = os.path.expanduser("~/Library/Caches/ms-playwright")
    candidates = (
        glob.glob(os.path.join(cache_root, "chromium-*", "chrome-mac-arm64", "*.app", "Contents", "MacOS", "*"))
        + ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
        + glob.glob(os.path.expanduser("~/.cache/hyperframes/chrome/chrome-headless-shell/*/*/chrome-headless-shell"))
    )
    for p in candidates:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return ""


def main():
    launch = {"headless": True}
    exe = find_chrome()
    if exe:
        launch["executable_path"] = exe
    with sync_playwright() as pw:
        browser = pw.chromium.launch(**launch)
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        page.goto(BASE + "/", wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector(".session-card", timeout=30000)
        page.wait_for_timeout(1000)

        # Dismiss any leftover toasts for clean captures
        page.evaluate("document.querySelectorAll('.toast').forEach(e => e.remove())")

        # Switcher open screenshot
        page.click("#btn-palette")
        page.wait_for_timeout(200)
        page.screenshot(path=os.path.join(SHOT_DIR, "palette_switcher_menu.png"))
        page.keyboard.press("Escape")
        page.wait_for_timeout(150)

        for key in WARM:
            page.evaluate(f"applyTheme('light'); applyPalette('{key}');")
            page.wait_for_timeout(350)
            page.screenshot(path=os.path.join(SHOT_DIR, f"palette_{key}_light.png"))

        # Dark warm examples
        for key in ("amber", "mocha", "terracotta", "coral"):
            page.evaluate(f"applyTheme('dark'); applyPalette('{key}');")
            page.wait_for_timeout(300)
            page.screenshot(path=os.path.join(SHOT_DIR, f"palette_{key}_dark.png"))

        # Restore default light amber
        page.evaluate("applyTheme('light'); applyPalette('amber');")
        ctx.close()

        # Mobile warm amber
        mctx = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        mp = mctx.new_page()
        mp.goto(BASE + "/", wait_until="domcontentloaded", timeout=60000)
        mp.wait_for_selector(".session-card", timeout=30000)
        mp.evaluate("applyTheme('light'); applyPalette('amber'); document.querySelectorAll('.toast').forEach(e => e.remove())")
        mp.wait_for_timeout(400)
        mp.screenshot(path=os.path.join(SHOT_DIR, "palette_amber_mobile.png"))
        mctx.close()

        # Build a 2x2 comparison board image (1600x1180)
        comp_ctx = browser.new_context(viewport={"width": 1640, "height": 1180}, device_scale_factor=1)
        cp = comp_ctx.new_page()
        cards = [
            ("amber", "1. 暖阳琥珀", "奶油纸感 · 焦糖琥珀"),
            ("terracotta", "2. 赤陶橘红", "暖陶杂志感 · 赤陶红圆润热烈"),
            ("mocha", "3. 燕麦摩卡", "拿铁奶咖 · 低饱和咖啡棕"),
            ("coral", "4. 蜜桃珊瑚", "蜜桃粉橘 · 珊瑚朱红点缀"),
        ]
        items_html = "".join(
            f'''<div class="item">
              <div class="cap"><b>{title}</b><span>{sub}</span></div>
              <img src="file://{SHOT_DIR}/palette_{key}_light.png" />
            </div>''' for key, title, sub in cards
        )
        html = f"""<!doctype html><html><head><meta charset="utf-8"><style>
          body {{ margin:0; padding:22px; background:#e9e4dc; font-family:-apple-system,'PingFang SC',sans-serif; color:#2a2118; }}
          .grid {{ display:grid; grid-template-columns:1fr 1fr; gap:20px; }}
          .item {{ background:#fff; border-radius:14px; overflow:hidden; box-shadow:0 6px 24px rgba(60,40,20,.12); border:1px solid rgba(0,0,0,.06); }}
          .cap {{ padding:11px 16px; display:flex; align-items:baseline; justify-content:space-between; background:#faf7f2; border-bottom:1px solid #eee5da; }}
          .cap b {{ font-size:17px; }}
          .cap span {{ font-size:12.5px; color:#8a7765; }}
          img {{ width:100%; height:490px; object-fit:cover; object-position:top left; display:block; }}
        </style></head><body><div class="grid">{items_html}</div></body></html>"""
        comp_path = os.path.join(SHOT_DIR, "_palette_compare.html")
        with open(comp_path, "w", encoding="utf-8") as f:
            f.write(html)
        cp.goto("file://" + comp_path)
        cp.wait_for_timeout(500)
        cp.screenshot(path=os.path.join(SHOT_DIR, "palette_warm_compare.png"), full_page=True)
        comp_ctx.close()
        browser.close()
    print("Saved palette screenshots to", SHOT_DIR)


if __name__ == "__main__":
    main()
