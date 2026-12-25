#!/usr/bin/env python3
"""Playwright end-to-end UI verification for Helm (desktop + mobile + themes).

Requires Playwright installed (on this machine: /opt/homebrew/bin/python3.11).
Safety: asserts via network listener that EVERY POST to /api/send, /api/spawn and
/api/broadcast carried dry_run=true; never clicks real send buttons.

Usage:
  /opt/homebrew/bin/python3.11 tests/verify_ui.py
"""
from __future__ import annotations

import json
import os
import sys
from playwright.sync_api import sync_playwright

BASE = os.environ.get("HELM_TEST_URL", "http://127.0.0.1:8765")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHOT_DIR = os.path.join(ROOT, "data", "screenshots")
SHOT_PREFIX = os.environ.get("HELM_SHOT_PREFIX", "")
os.makedirs(SHOT_DIR, exist_ok=True)


def shot_path(name):
    return os.path.join(SHOT_DIR, SHOT_PREFIX + name)


def run():
    errors = []
    non_dry_posts = []

    with sync_playwright() as pw:
        import glob
        launch_kwargs = {"headless": True}
        # Auto-detect a locally cached Chromium binary when Playwright's pinned build is absent
        cache_root = os.path.expanduser("~/Library/Caches/ms-playwright")
        pinned = glob.glob(os.path.join(cache_root, "chromium_headless_shell-*")) + glob.glob(os.path.join(cache_root, "chromium-*"))
        candidates = (
            glob.glob(os.path.join(cache_root, "chromium-*", "chrome-mac-arm64", "*.app", "Contents", "MacOS", "*"))
            + ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
            + glob.glob(os.path.expanduser("~/.cache/hyperframes/chrome/chrome-headless-shell/*/*/chrome-headless-shell"))
        )
        for pat in candidates:
            if os.path.isfile(pat) and os.access(pat, os.X_OK):
                launch_kwargs["executable_path"] = pat
                break
        browser = pw.chromium.launch(**launch_kwargs)
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
        page.on("console", lambda msg: errors.append(f"console.error: {msg.text}") if msg.type == "error" else None)

        def on_request(req):
            if req.method == "POST" and any(req.url.endswith(p) for p in ("/api/send", "/api/spawn", "/api/broadcast")):
                try:
                    body = json.loads(req.post_data or "{}")
                except Exception:
                    body = {}
                if body.get("dry_run") is not True:
                    non_dry_posts.append((req.url, body))

        page.on("request", on_request)

        print("[1] Load desktop page...")
        page.goto(BASE + "/", wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector(".session-card", timeout=30000)
        page.wait_for_timeout(800)

        cards_count = page.locator(".session-card").count()
        attn_count = page.locator("#lane-needs_attention .session-card").count()
        print(f"    total rendered cards={cards_count}, lane1 cards={attn_count}")
        assert cards_count >= 1, "expected real sessions rendered"
        assert "等你拍板" in page.locator("#board").inner_text()

        # Lane collapse/expand ("展开其余 N 项") check
        more_btn = page.locator(".lane-more-btn").first
        if more_btn.count() > 0:
            lane_sel = more_btn.get_attribute("data-expand-lane")
            before_n = page.locator(f"#lane-{lane_sel} .session-card").count()
            more_btn.click()
            page.wait_for_timeout(200)
            after_n = page.locator(f"#lane-{lane_sel} .session-card").count()
            assert after_n > before_n, f"expanding lane {lane_sel} should reveal more cards ({before_n} -> {after_n})"
            page.click(f'.lane-more-btn[data-expand-lane="{lane_sel}"]')
            page.wait_for_timeout(200)
            assert page.locator(f"#lane-{lane_sel} .session-card").count() == before_n
            print(f"    lane expand/collapse verified on {lane_sel}: {before_n} -> {after_n} -> {before_n}")

        # First-screen focus check: no watch <select> clutter on cards
        assert page.locator(".session-card select.watch-select").count() == 0, "cards should not render watch-level selects"

        # Check Chinese Codex short titles present
        board_text = page.locator("#board").inner_text()
        assert ("怪兽别装了" in board_text) or ("推荐热门2D小游戏风格" in board_text) or ("算法课程学习" in board_text) or ("games" in board_text), "expected Codex Chinese project titles/cwd"
        page.screenshot(path=shot_path("desktop_light_board.png"), full_page=False)

        print("[2] Test agent tab filter (Codex) and project tree click...")
        page.click('#agent-tabs .agent-tab[data-agent="codex"]')
        page.wait_for_timeout(300)
        assert page.locator("#filter-desc").inner_text().find("Codex") >= 0
        # Click a project in sidebar tree
        page.click('.project-item[data-path]:not([data-path=""]) >> nth=0')
        page.wait_for_timeout(300)
        print("    filter desc:", page.locator("#filter-desc").inner_text())
        # Reset filters
        page.evaluate("state.projectFilter=''; state.subFilter=''; state.agentFilter='all'; renderAll();")
        page.wait_for_timeout(200)

        print("[3] Open detail drawer, verify messages/images/git tabs and watch buttons...")
        page.click('#lane-needs_attention .btn-detail >> nth=0')
        page.wait_for_selector('#detail-drawer.open', timeout=10000)
        page.wait_for_timeout(1200)
        drawer_text = page.locator('#detail-drawer').inner_text()
        print("    drawer opened, len(text)=", len(drawer_text))
        assert len(drawer_text) > 40
        page.click('.drawer-tab[data-tab="images"]')
        page.wait_for_timeout(200)
        page.click('.drawer-tab[data-tab="git"]')
        page.wait_for_timeout(200)
        page.click('.drawer-tab[data-tab="messages"]')
        page.screenshot(path=shot_path("desktop_drawer.png"))
        page.click('#drawer-close')
        page.wait_for_timeout(300)

        print("[4] Test 3-level dispatch modal + local directory browser + subdir + dry-run preview...")
        page.click('#btn-new-dispatch')
        page.wait_for_selector('#dispatch-modal.open')
        page.click('#dispatch-agent-options .agent-opt[data-provider="codex"]')
        # Select games root in cwd dropdown
        page.select_option('#dispatch-cwd-select', '/Users/simon/Desktop/dev/code/games')
        page.wait_for_timeout(800)
        # Check existing sessions loaded for games cwd
        ex_count = page.locator('#dispatch-session-select option').count()
        print("    existing sessions for games cwd:", ex_count)
        # Subdir dropdown scanned from API
        sub_opts = page.locator('#dispatch-subdir-select option').count()
        print("    subdir options count:", sub_opts)
        assert sub_opts > 3, "expected subdirectories of games scanned"

        # Switch to existing session mode and verify selection
        page.click('input[name="dispatch-mode"][value="existing"]')
        page.wait_for_timeout(200)
        assert page.is_visible('#dispatch-existing-wrap')
        # Switch back to spawn for command preview
        page.click('input[name="dispatch-mode"][value="spawn"]')

        # Directory browser flow
        page.click('#btn-browse-dirs')
        page.wait_for_timeout(500)
        assert page.is_visible('#dir-browser')
        assert page.locator('#dir-list .dir-row').count() > 0
        print("    directory browser rows:", page.locator('#dir-list .dir-row').count())
        page.click('#btn-dir-choose')  # picks current directory (/games)
        page.wait_for_timeout(400)

        # Subdir select + checklist + prompt
        page.select_option('#dispatch-subdir-select', index=1)
        page.fill('#dispatch-prompt', 'Playwright 验证派单（dry-run 预览）')
        page.check('input.dsp-cl[value="yoola-hide-debug"]')
        page.wait_for_timeout(200)
        page.locator('details.prompt-preview summary').click()
        assert 'PROJECT.md' in page.locator('#dispatch-prompt-preview').inner_text()
        page.click('#btn-dispatch-dryrun')
        page.wait_for_timeout(1200)
        dry_txt = page.locator('#dispatch-dryrun-box').inner_text()
        assert 'dry_run' in dry_txt and 'codex' in dry_txt, f"unexpected dry-run box: {dry_txt[:200]}"
        page.screenshot(path=shot_path("desktop_dispatch_dryrun.png"))
        page.click('#dispatch-modal [data-close-modal]')
        page.wait_for_timeout(200)

        print("[5] Test broadcast modal + dry-run safety preview + checklist management UI...")
        page.click('#btn-broadcast')
        page.wait_for_selector('#broadcast-modal.open')
        page.click('#broadcast-modal .bc-preset[data-preset="autopilot"]')
        page.wait_for_timeout(200)
        if page.locator('input.bc-target-cb:checked').count() == 0:
            # Live data may have no autopilot sessions at the moment -> fall back to sendable Codex targets
            page.click('#broadcast-modal .bc-preset[data-preset="codex"]')
            page.wait_for_timeout(200)
        checked = page.locator('input.bc-target-cb:checked').count()
        print("    broadcast pre-checked targets:", checked)
        page.check('input.bc-cl[value="yoola-hide-debug"]')
        page.click('#btn-bc-dryrun')
        page.wait_for_function("document.querySelector('#bc-dryrun-box').innerText.includes('results')", timeout=15000)
        bc_txt = page.locator('#bc-dryrun-box').inner_text()
        assert 'dry_run' in bc_txt
        page.click('#btn-toggle-cl-mgmt')
        page.wait_for_timeout(200)
        assert page.locator('#cl-list .cl-manage-item').count() >= 4
        page.screenshot(path=shot_path("desktop_broadcast_modal.png"))
        page.click('#broadcast-modal [data-close-modal]')

        print("[6] Test dark theme toggle...")
        page.click('#btn-theme')
        page.wait_for_timeout(300)
        assert page.get_attribute('html', 'data-theme') == 'dark'
        page.screenshot(path=shot_path("desktop_dark_board.png"))
        page.click('#btn-theme')
        page.wait_for_timeout(200)
        assert page.get_attribute('html', 'data-theme') == 'light'

        print("[7] Test MiniMax playtest handoff modal...")
        page.evaluate("state.viewMode='all'; state.projectFilter=''; state.agentFilter='all'; state.mobileLane='ready_or_done'; renderAll();")
        page.wait_for_timeout(300)
        pt_btn = page.locator('.btn-playtest >> nth=0')
        if pt_btn.count() > 0:
            pt_btn.click()
            page.wait_for_selector('#playtest-modal.open')
            assert 'MiniMax' in page.locator('#pt-text').input_value()
            page.click('#playtest-modal [data-close-modal]')

        print("[8] Test followed-only homepage + follow picker (projects & sessions across agents)...")
        import urllib.request
        orig_follows = json.loads(urllib.request.urlopen(BASE + "/api/follows", timeout=15).read().decode())
        try:
            # Fresh context so localStorage is clean -> defaults to followed view
            fctx = browser.new_context(viewport={"width": 1440, "height": 900})
            fpage = fctx.new_page()
            fpage.on("pageerror", lambda e: errors.append(f"follow pageerror: {e}"))
            fpage.on("console", lambda msg: errors.append(f"follow console.error: {msg.text}") if msg.type == "error" else None)
            fpage.on("request", on_request)
            fpage.goto(BASE + "/", wait_until="domcontentloaded", timeout=60000)
            fpage.wait_for_selector(".session-card", timeout=30000)
            assert fpage.evaluate("state.viewMode") == "followed", "homepage must default to followed view"

            # Every rendered card must belong to a followed project or session
            not_followed_shown = fpage.evaluate("""(() => {
                const ids = Array.from(document.querySelectorAll('.session-card')).map(e => e.dataset.uid);
                return ids.filter(uid => {
                    const s = state.overview.sessions.find(x => x.uid === uid);
                    return s && !isSessionFollowed(s);
                });
            })()""")
            assert not not_followed_shown, f"unfollowed sessions shown on homepage: {not_followed_shown[:5]}"
            fpage.screenshot(path=shot_path("followed_homepage.png"))

            # Open follow picker -> MyFlicker projects
            fpage.click('#btn-open-follow-picker')
            fpage.wait_for_selector('#follow-picker-modal.open')
            fpage.click('#fp-agent-bar [data-fpagent="myflicker"]')
            fpage.wait_for_timeout(200)
            mf_rows = fpage.locator('#fp-list .fp-row').count()
            print("    MyFlicker candidate project rows:", mf_rows)
            assert mf_rows >= 1, "expected MyFlicker projects in picker"
            # Follow a MyFlicker project (or verify already followed)
            before_proj_cnt = fpage.evaluate("followsData().projects.length")
            fpage.click('#fp-list .fp-row .fp-toggle-btn >> nth=0')
            fpage.wait_for_timeout(500)
            after_proj_cnt = fpage.evaluate("followsData().projects.length")
            print(f"    project follow count changed: {before_proj_cnt} -> {after_proj_cnt}")
            assert after_proj_cnt != before_proj_cnt, "clicking project toggle must change followed projects count"

            # Switch to sessions tab, filter Codex, follow/unfollow a session
            fpage.click('#fp-tab-sessions')
            fpage.click('#fp-agent-bar [data-fpagent="codex"]')
            fpage.fill('#fp-search', 'games')
            fpage.wait_for_timeout(400)
            s_rows = fpage.locator('#fp-list .fp-row').count()
            print("    Codex session candidates matching 'games':", s_rows)
            assert s_rows > 0
            fpage.screenshot(path=shot_path("follow_picker_sessions.png"))
            fpage.click('#fp-list .fp-row .fp-toggle-btn >> nth=0')
            fpage.wait_for_timeout(500)

            # Click done -> switches to followed view & closes modal
            fpage.click('#btn-fp-done')
            fpage.wait_for_timeout(600)
            assert not fpage.is_visible('#follow-picker-modal')
            assert fpage.evaluate("state.viewMode") == "followed"

            # Reload page -> follows persist
            fpage.reload(wait_until="domcontentloaded")
            fpage.wait_for_selector(".session-card", timeout=30000)
            reloaded_follows = fpage.evaluate("followsData()")
            assert len(reloaded_follows["projects"]) == after_proj_cnt, "follows must persist across page reload"
            fctx.close()
        finally:
            # Restore user's original follows on the server
            req = urllib.request.Request(
                BASE + "/api/follows",
                data=json.dumps({"action": "set", "projects": orig_follows.get("projects", []), "sessions": orig_follows.get("sessions", [])}).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST",
            )
            urllib.request.urlopen(req, timeout=15).read()
            print("    restored original follows on server")
            page.evaluate("loadOverview(true)")

        context.close()

        # Mobile H5 verification (390x844)
        print("[9] Mobile viewport (iPhone 14 size 390x844) checks...")
        mctx = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        mpage = mctx.new_page()
        mpage.on("pageerror", lambda e: errors.append(f"mobile pageerror: {e}"))
        mpage.on("console", lambda msg: errors.append(f"mobile console.error: {msg.text}") if msg.type == "error" else None)
        mpage.goto(BASE + "/", wait_until="domcontentloaded", timeout=60000)
        mpage.wait_for_selector(".session-card", timeout=30000)
        assert mpage.is_visible('#mobile-lane-tabs')
        assert mpage.is_visible('#btn-sidebar')
        # Switch mobile lane tabs
        mpage.click('#mobile-lane-tabs .m-lane-btn[data-lane="autopilot"]')
        mpage.wait_for_timeout(200)
        assert mpage.evaluate("state.mobileLane") == 'autopilot'
        mpage.screenshot(path=shot_path("mobile_autopilot_light.png"))
        mpage.click('#mobile-lane-tabs .m-lane-btn[data-lane="needs_attention"]')
        mpage.wait_for_timeout(200)
        mpage.screenshot(path=shot_path("mobile_attention_light.png"))
        # Mobile sidebar drawer
        mpage.click('#btn-sidebar')
        mpage.wait_for_timeout(300)
        assert mpage.evaluate("document.querySelector('#sidebar').classList.contains('open')")
        mpage.click('#btn-close-sidebar')
        # Mobile dispatch modal
        mpage.click('#btn-new-dispatch')
        mpage.wait_for_selector('#dispatch-modal.open')
        mpage.wait_for_timeout(300)
        mpage.screenshot(path=shot_path("mobile_dispatch_modal.png"))
        mpage.click('#dispatch-modal [data-close-modal]')
        mpage.close()
        mctx.close()
        browser.close()

    assert not errors, "Browser JS errors detected:\n" + "\n".join(errors)
    assert not non_dry_posts, f"Non-dry-run delivery POSTs detected (safety violation): {non_dry_posts}"
    print("\nALL PLAYWRIGHT CHECKS PASSED. Zero console errors. Zero real delivery requests.")
    print("Screenshots saved under:", SHOT_DIR)


if __name__ == "__main__":
    run()
