import io
import os
import socket
import tempfile
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from fastapi.testclient import TestClient

from luna import app as luna_app
from luna.clipper import branding_assets

VALID_MP3 = b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"\x00" * 64
PUBLIC_ADDR_INFO = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]


class _FakeHeaders(dict):
    def get(self, key, default=None):
        low = str(key).lower()
        for k, v in self.items():
            if str(k).lower() == low:
                return v
        return default


class _FakeHTTPResponse:
    def __init__(self, body: bytes, content_type: str = "audio/mpeg", content_length=None):
        self._buf = io.BytesIO(body)
        hdrs = {"Content-Type": content_type}
        if content_length is not None:
            hdrs["Content-Length"] = str(content_length)
        self.headers = _FakeHeaders(hdrs)

    def read(self, size=-1):
        return self._buf.read(size)

    def close(self):
        self._buf.close()


class _FakeOpener:
    def __init__(self, responder):
        self._responder = responder

    def open(self, req, timeout=12):
        return self._responder(req.full_url, timeout)


class TestSfxImport(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.output_dir = os.path.join(self._tmp.name, "output")
        self.custom_dir = os.path.join(self._tmp.name, "custom_sfx")
        self.custom_dir_2 = os.path.join(self._tmp.name, "custom_sfx_2")
        os.makedirs(self.output_dir, exist_ok=True)
        os.makedirs(self.custom_dir, exist_ok=True)
        os.makedirs(self.custom_dir_2, exist_ok=True)

        self.env_updates = []
        self._orig_env = os.environ.get("SFX_ASSETS_DIR")
        os.environ.pop("SFX_ASSETS_DIR", None)

        self._p_out = patch.object(luna_app, "OUTPUT_DIR", self.output_dir)
        self._p_env = patch.object(luna_app, "_update_env_file", side_effect=self._record_env)
        self._p_out.start()
        self._p_env.start()
        self.client = TestClient(luna_app.app)

    def tearDown(self):
        self._p_env.stop()
        self._p_out.stop()
        if self._orig_env is None:
            os.environ.pop("SFX_ASSETS_DIR", None)
        else:
            os.environ["SFX_ASSETS_DIR"] = self._orig_env
        self._tmp.cleanup()

    def _record_env(self, updates):
        self.env_updates.append(dict(updates))
        for k, v in updates.items():
            os.environ[k] = str(v)

    def test_storage_get_put_reset(self):
        r = self.client.get("/api/analyze/assets/sfx/storage")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertFalse(body["is_custom"])
        self.assertTrue(body["writable"])
        self.assertEqual(os.path.abspath(body["path"]), os.path.abspath(body["default_path"]))

        r_put = self.client.put("/api/analyze/assets/sfx/storage", json={"path": self.custom_dir})
        self.assertEqual(r_put.status_code, 200)
        put_body = r_put.json()
        self.assertTrue(put_body["is_custom"])
        self.assertTrue(put_body["writable"])
        self.assertEqual(os.path.abspath(put_body["path"]), os.path.abspath(self.custom_dir))
        self.assertEqual(self.env_updates[-1], {"SFX_ASSETS_DIR": os.path.abspath(self.custom_dir)})

        r_reset = self.client.put("/api/analyze/assets/sfx/storage", json={"path": ""})
        self.assertEqual(r_reset.status_code, 200)
        reset_body = r_reset.json()
        self.assertFalse(reset_body["is_custom"])
        self.assertEqual(os.path.abspath(reset_body["path"]), os.path.abspath(reset_body["default_path"]))
        self.assertEqual(self.env_updates[-1], {"SFX_ASSETS_DIR": ""})
        self.assertNotIn("SFX_ASSETS_DIR", os.environ)

    def test_storage_validation_errors(self):
        r_rel = self.client.put("/api/analyze/assets/sfx/storage", json={"path": "relative/path"})
        self.assertEqual(r_rel.status_code, 400)

        file_path = os.path.join(self._tmp.name, "not_a_dir.txt")
        with open(file_path, "w", encoding="utf-8") as fh:
            fh.write("x")
        r_file = self.client.put("/api/analyze/assets/sfx/storage", json={"path": file_path})
        self.assertEqual(r_file.status_code, 400)

        with patch.object(branding_assets.storage_manager, "is_writable", return_value=False):
            r_ro = self.client.put("/api/analyze/assets/sfx/storage", json={"path": self.custom_dir})
            self.assertEqual(r_ro.status_code, 400)

    def test_myinstants_import_selects_main_button_and_dedupes(self):
        html_doc = """
        <html>
          <head><meta property="og:title" content="Vine Boom - Sound Button" /></head>
          <body>
            <button data-url="/media/sounds/sidebar-wrong.mp3">Wrong</button>
            <button id="instant-page-button-element" data-url="/media/sounds/vine-boom.mp3">Play</button>
          </body>
        </html>
        """.encode("utf-8")
        requested = []

        def responder(url, timeout):
            requested.append(url)
            if url.endswith("/media/sounds/vine-boom.mp3"):
                return _FakeHTTPResponse(VALID_MP3, "audio/mpeg")
            return _FakeHTTPResponse(html_doc, "text/html; charset=utf-8")

        self.client.put("/api/analyze/assets/sfx/storage", json={"path": self.custom_dir})
        with (
            patch("socket.getaddrinfo", return_value=PUBLIC_ADDR_INFO),
            patch("urllib.request.build_opener", return_value=_FakeOpener(responder)),
            patch.object(branding_assets, "_probe_audio_duration", return_value=1.2),
        ):
            r1 = self.client.post(
                "/api/analyze/assets/sfx/import-url",
                json={"url": "https://www.myinstants.com/en/instant/vine-boom-12345/"},
            )
            r2 = self.client.post(
                "/api/analyze/assets/sfx/import-url",
                json={"url": "https://www.myinstants.com/en/instant/vine-boom-12345/"},
            )

        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertIn("https://www.myinstants.com/media/sounds/vine-boom.mp3", requested)
        self.assertNotIn("https://www.myinstants.com/media/sounds/sidebar-wrong.mp3", requested)
        d1, d2 = r1.json(), r2.json()
        self.assertTrue(d1["is_custom_dir"])
        self.assertEqual(os.path.abspath(d1["saved_dir"]), os.path.abspath(self.custom_dir))
        self.assertEqual(d1["source_url"], "https://www.myinstants.com/en/instant/vine-boom-12345/")
        self.assertEqual(d1["stored_filename"], "vine-boom.mp3")
        self.assertEqual(d2["stored_filename"], "vine-boom-2.mp3")
        self.assertTrue(os.path.isfile(os.path.join(self.custom_dir, "vine-boom.mp3")))
        self.assertTrue(os.path.isfile(os.path.join(self.custom_dir, "vine-boom-2.mp3")))

    def test_myinstants_list_page_rejected(self):
        with patch("socket.getaddrinfo", return_value=PUBLIC_ADDR_INFO):
            r = self.client.post(
                "/api/analyze/assets/sfx/import-url",
                json={"url": "https://www.myinstants.com/en/index/us/"},
            )
        self.assertEqual(r.status_code, 400)
        self.assertIn("Paste a single MyInstants sound page URL (/instant/...), not a list page.", r.json()["detail"])

    def test_direct_audio_import_and_content_type_fallback(self):
        def responder(url, timeout):
            return _FakeHTTPResponse(VALID_MP3, "audio/mpeg")

        with (
            patch("socket.getaddrinfo", return_value=PUBLIC_ADDR_INFO),
            patch("urllib.request.build_opener", return_value=_FakeOpener(responder)),
            patch.object(branding_assets, "_probe_audio_duration", return_value=2.0),
        ):
            r = self.client.post(
                "/api/analyze/assets/sfx/import-url",
                json={"url": "https://example.com/sfx/download?id=9"},
            )
        self.assertEqual(r.status_code, 200)
        rec = r.json()
        self.assertEqual(rec["filename"], "download.mp3")
        self.assertFalse(rec["is_custom_dir"])
        self.assertEqual(rec["source_url"], "https://example.com/sfx/download?id=9")

    def test_ssrf_blocks_private_hosts_schemes_and_redirects(self):
        bad_urls = [
            "file:///etc/passwd",
            "ftp://example.com/boom.mp3",
            "http://localhost/boom.mp3",
            "http://127.0.0.1/boom.mp3",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.5/boom.mp3",
            "http://192.168.1.10/boom.mp3",
            "http://[::1]/boom.mp3",
        ]
        for bad in bad_urls:
            r = self.client.post("/api/analyze/assets/sfx/import-url", json={"url": bad})
            self.assertEqual(r.status_code, 400, f"Expected 400 for {bad}, got {r.status_code}")

        def redirect_to_private(url, timeout):
            raise urllib.error.HTTPError(
                url, 302, "Found", _FakeHeaders({"Location": "http://127.0.0.1/secret.mp3"}), None
            )

        with (
            patch("socket.getaddrinfo", return_value=PUBLIC_ADDR_INFO),
            patch("urllib.request.build_opener", return_value=_FakeOpener(redirect_to_private)),
        ):
            r_redir = self.client.post(
                "/api/analyze/assets/sfx/import-url",
                json={"url": "https://example.com/start.mp3"},
            )
        self.assertEqual(r_redir.status_code, 400)

    def test_limits_size_and_duration_cleanup_no_orphans(self):
        oversized = VALID_MP3 + b"\x00" * (branding_assets.MAX_SFX_BYTES + 10)
        with (
            patch("socket.getaddrinfo", return_value=PUBLIC_ADDR_INFO),
            patch("urllib.request.build_opener", return_value=_FakeOpener(lambda u, t: _FakeHTTPResponse(oversized))),
        ):
            r_big = self.client.post(
                "/api/analyze/assets/sfx/import-url",
                json={"url": "https://example.com/big.mp3"},
            )
        self.assertEqual(r_big.status_code, 400)
        self.assertEqual(branding_assets.list_assets()["sfx"], [])

        self.client.put("/api/analyze/assets/sfx/storage", json={"path": self.custom_dir})
        with (
            patch("socket.getaddrinfo", return_value=PUBLIC_ADDR_INFO),
            patch("urllib.request.build_opener", return_value=_FakeOpener(lambda u, t: _FakeHTTPResponse(VALID_MP3))),
            patch.object(branding_assets, "_probe_audio_duration", return_value=16.5),
        ):
            r_long = self.client.post(
                "/api/analyze/assets/sfx/import-url",
                json={"url": "https://example.com/too-long.mp3"},
            )
        self.assertEqual(r_long.status_code, 400)
        self.assertEqual(os.listdir(self.custom_dir), [])
        self.assertEqual(branding_assets.list_assets()["sfx"], [])

    def test_change_folder_keeps_old_assets_and_delete_policy(self):
        # Save one in default dir
        with patch.object(branding_assets, "_probe_audio_duration", return_value=1.0):
            r_def = self.client.post("/api/analyze/assets/sfx?filename=def.mp3", content=VALID_MP3)
        self.assertEqual(r_def.status_code, 200)
        rec_def = r_def.json()
        def_path = os.path.join(rec_def["saved_dir"], rec_def["stored_filename"])
        self.assertTrue(os.path.isfile(def_path))

        # Switch to custom dir 1 and save another
        self.client.put("/api/analyze/assets/sfx/storage", json={"path": self.custom_dir})
        with patch.object(branding_assets, "_probe_audio_duration", return_value=1.0):
            r_cust = self.client.post("/api/analyze/assets/sfx?filename=cust.mp3", content=VALID_MP3)
        self.assertEqual(r_cust.status_code, 200)
        rec_cust = r_cust.json()
        cust_path = os.path.join(self.custom_dir, rec_cust["stored_filename"])
        self.assertTrue(rec_cust["is_custom_dir"])
        self.assertTrue(os.path.isfile(cust_path))

        # Switch to custom dir 2; both previous assets must still resolve and validate
        self.client.put("/api/analyze/assets/sfx/storage", json={"path": self.custom_dir_2})
        self.assertEqual(branding_assets.validate_sfx_asset(rec_def["asset_id"]), def_path)
        self.assertEqual(branding_assets.validate_sfx_asset(rec_cust["asset_id"]), cust_path)
        self.assertEqual(self.client.get(rec_cust["url"]).status_code, 200)
        self.assertEqual(self.client.get(rec_def["url"]).status_code, 200)

        # Delete custom asset: index entry gone, physical file KEPT
        r_del_cust = self.client.delete(f"/api/analyze/assets/sfx/{rec_cust['asset_id']}")
        self.assertEqual(r_del_cust.status_code, 200)
        self.assertTrue(os.path.isfile(cust_path))

        # Delete default asset: index entry gone, physical file REMOVED
        r_del_def = self.client.delete(f"/api/analyze/assets/sfx/{rec_def['asset_id']}")
        self.assertEqual(r_del_def.status_code, 200)
        self.assertFalse(os.path.exists(def_path))


if __name__ == "__main__":
    unittest.main()
