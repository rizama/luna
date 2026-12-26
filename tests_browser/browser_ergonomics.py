"""Browser E2E test for v3.3.1 ergonomics: Light Mode selection, Guide subtitle count, and Workspace inline rename.

Run with: python -m unittest discover -s tests_browser -t . -p 'browser_*.py'
"""
import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import uvicorn
from playwright.sync_api import expect, sync_playwright

import luna.app as app_module
from tests_browser.browser_smoke import _free_port


class BrowserErgonomicsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)

        yt_dir = os.path.join(cls.tmp.name, "02-YouTube-Full", "yt-demo")
        os.makedirs(yt_dir)
        yt_video = os.path.join(yt_dir, "video.mp4")
        with open(yt_video, "wb") as f:
            f.write(b"0" * 1024)
        with open(os.path.join(yt_dir, "meta.json"), "w", encoding="utf-8") as f:
            json.dump([{
                "project_id": "yt-demo",
                "workspace_name": "Demo Video WS",
                "platform": "youtube",
                "action": "type_yt_video",
                "folder_path": yt_dir,
                "created_at": time.time(),
                "files": [{"id": "v1", "title": "Full Video", "filename": "video.mp4", "file_path": yt_video}],
            }], f)

        clip_dir = os.path.join(cls.tmp.name, "01-AI-Clipper", "clip-demo")
        os.makedirs(clip_dir)
        clip_video = os.path.join(clip_dir, "short_01.mp4")
        with open(clip_video, "wb") as f:
            f.write(b"0" * 1024)
        with open(os.path.join(clip_dir, "meta.json"), "w", encoding="utf-8") as f:
            json.dump([{
                "project_id": "clip-demo",
                "workspace_name": "Demo Clipper WS",
                "platform": "youtube",
                "action": "type_yt_ai_clip",
                "folder_path": clip_dir,
                "created_at": time.time(),
                "files": [{
                    "id": "c1",
                    "title": "Original Hook Clip",
                    "filename": "short_01.mp4",
                    "file_path": clip_video,
                    "virality_score": 88,
                }],
            }], f)

        for patcher in (
            patch.dict(os.environ, {"MEDIA_STORAGE_DIR": cls.tmp.name}),
            patch.object(app_module, "BASE_DIR", cls.tmp.name),
        ):
            patcher.start()
            cls.addClassCleanup(patcher.stop)

        port = _free_port()
        cls.origin = f"http://127.0.0.1:{port}"
        server = uvicorn.Server(uvicorn.Config(app_module.app, host="127.0.0.1", port=port, log_level="warning"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()

        def stop_server():
            server.should_exit = True
            thread.join(10)

        cls.addClassCleanup(stop_server)
        deadline = time.time() + 20
        while not server.started:
            if time.time() > deadline:
                raise RuntimeError("server did not start")
            time.sleep(0.1)

        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 1440, "height": 900})
        self.page.add_init_script(
            "try { if (location.protocol.startsWith('http')) localStorage.setItem('luna_whats_new_v310', '1'); } catch (_) {}"
        )
        self.page.set_default_navigation_timeout(90000)
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.addCleanup(self.page.close)

    def test_light_mode_selection_rule_and_guide_subtitle_count(self):
        page = self.page
        page.goto(f"{self.origin}/")
        page.evaluate("localStorage.setItem('luna_ui_theme', 'light'); document.documentElement.setAttribute('data-theme', 'light');")
        selection_rule = page.evaluate("""() => {
            for (const sheet of document.styleSheets) {
                let rules;
                try { rules = sheet.cssRules; } catch (_) { continue; }
                for (const r of rules) {
                    if (r.selectorText && r.selectorText.includes('html[data-theme="light"] ::selection')) {
                        return { bg: r.style.backgroundColor, color: r.style.color };
                    }
                }
            }
            return null;
        }""")
        self.assertIsNotNone(selection_rule, "Light mode ::selection CSS rule not loaded")
        self.assertEqual(selection_rule["color"], "rgb(23, 23, 23)")
        self.assertIn("23, 23, 23", selection_rule["bg"])

        page.goto(f"{self.origin}/#guide")
        studio_tab = page.locator('button[data-guide-tab="studio"]')
        expect(studio_tab).to_be_visible(timeout=20000)
        studio_tab.click()
        expect(page.locator("#tab-studio")).to_be_visible(timeout=20000)
        guide_text = page.locator("#tab-studio").inner_text()
        self.assertIn("4 subtitle styles", guide_text)
        self.assertNotIn("Pill Box", guide_text)
        self.assertNotIn("Condensed Impact", guide_text)
        self.assertEqual(self.errors, [])

    def test_inline_rename_standard_and_clipper_workspaces(self):
        page = self.page

        # 1. Standard workspace inline rename + Enter persists across reload + Escape cancels without PATCH
        page.goto(f"{self.origin}/#vault-project/yt-demo")
        expect(page.locator("#projectDetailPageTitle")).to_have_text("Demo Video WS", timeout=20000)

        page.click("#projectDetailPageTitle")
        inline_input = page.locator(".luna-inline-rename-input")
        expect(inline_input).to_be_visible(timeout=20000)
        inline_input.fill("Renamed Video WS")
        with page.expect_response(lambda r: "/api/vault/project/yt-demo/rename" in r.url and r.request.method == "PATCH") as resp_info:
            inline_input.press("Enter")
        self.assertEqual(resp_info.value.status, 200)
        expect(page.locator("#projectDetailPageTitle")).to_have_text("Renamed Video WS", timeout=20000)

        patch_calls = []
        page.on("request", lambda req: patch_calls.append(req.url) if req.method == "PATCH" else None)
        page.click("#btnInlineRenameWorkspace")
        expect(inline_input).to_be_visible(timeout=20000)
        inline_input.fill("Cancelled Name")
        inline_input.press("Escape")
        expect(page.locator("#projectDetailPageTitle")).to_have_text("Renamed Video WS", timeout=20000)
        self.assertEqual(patch_calls, [])

        page.reload()
        expect(page.locator("#projectDetailPageTitle")).to_have_text("Renamed Video WS", timeout=20000)

        # 2. AI Clipper workspace header and clip title inline rename + persistence across reload
        page.goto(f"{self.origin}/#vault-project/clip-demo")
        expect(page.locator("#clipperWorkspaceTitle")).to_have_text("Demo Clipper WS", timeout=20000)
        page.click("#clipperWorkspaceTitle")
        expect(inline_input).to_be_visible(timeout=20000)
        inline_input.fill("Renamed Clipper WS")
        with page.expect_response(lambda r: "/api/vault/project/clip-demo/rename" in r.url and r.request.method == "PATCH") as resp_ws:
            inline_input.press("Enter")
        self.assertEqual(resp_ws.value.status, 200)
        expect(page.locator("#clipperWorkspaceTitle")).to_have_text("Renamed Clipper WS", timeout=20000)

        clip_title = page.locator("#clip-title-c1")
        expect(clip_title).to_have_text("Original Hook Clip", timeout=20000)
        clip_title.click()
        expect(inline_input).to_be_visible(timeout=20000)
        inline_input.fill("Renamed Hook Clip")
        with page.expect_response(lambda r: "/api/vault/item/c1/rename" in r.url and r.request.method == "PATCH") as resp_clip:
            inline_input.press("Enter")
        self.assertEqual(resp_clip.value.status, 200)
        expect(clip_title).to_have_text("Renamed Hook Clip", timeout=20000)

        page.reload()
        expect(page.locator("#clipperWorkspaceTitle")).to_have_text("Renamed Clipper WS", timeout=20000)
        expect(page.locator("#clip-title-c1")).to_have_text("Renamed Hook Clip", timeout=20000)
        self.assertEqual(self.errors, [])


if __name__ == "__main__":
    unittest.main()
