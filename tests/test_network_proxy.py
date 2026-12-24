"""The optional LUNA_PROXY setting: parsing, masking, and every platform request using it. No network."""
import os
import socket
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import luna.app as app_module
from luna.clipper import config, downloader
from luna.clipper.fast_http import caption_api_options, create_youtube_dl
from luna.clipper.transcriber import _fetch_subtitle_url_with_backoff

HTTP_PROXY = "http://me:secret@127.0.0.1:8080"
SOCKS_PROXY = "socks5h://127.0.0.1:1080"


def _proxy(value):
    return patch.dict(os.environ, {"LUNA_PROXY": value})


class TestProxyConfig(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(config.normalize_proxy_url(f" {SOCKS_PROXY} "), SOCKS_PROXY)
        self.assertEqual(config.normalize_proxy_url(""), "")
        for bad in ("ftp://x", "not a proxy", "127.0.0.1:8080", "http://", "http://h:99999", "http://h:x", "http://a\nb"):
            self.assertIsNone(config.normalize_proxy_url(bad), bad)

    def test_socks5_resolves_names_through_the_proxy(self):
        for url in ("socks5://127.0.0.1:1080", "SOCKS5://127.0.0.1:1080"):
            self.assertEqual(config.normalize_proxy_url(url), SOCKS_PROXY)
        with _proxy("socks5://me:pw@127.0.0.1:1080"):
            self.assertEqual(config.requests_proxies()["https"], "socks5h://me:pw@127.0.0.1:1080")

    def test_mask_hides_only_the_password(self):
        self.assertEqual(config.mask_proxy_url(HTTP_PROXY), "http://me:****@127.0.0.1:8080")
        self.assertEqual(config.mask_proxy_url("http://me:pw@[::1]:8080"), "http://me:****@[::1]:8080")
        self.assertEqual(config.mask_proxy_url(SOCKS_PROXY), SOCKS_PROXY)
        self.assertEqual(config.mask_proxy_url(""), "")

    def test_requests_proxies(self):
        with _proxy(HTTP_PROXY):
            self.assertEqual(config.requests_proxies(), {"http": HTTP_PROXY, "https": HTTP_PROXY})
        with _proxy(""):
            self.assertIsNone(config.requests_proxies())


class TestProxyIsUsed(unittest.TestCase):
    def test_every_yt_dlp_instance_gets_the_proxy(self):
        mod = MagicMock()
        with _proxy(SOCKS_PROXY):
            create_youtube_dl({"quiet": True}, ytdlp_mod=mod)
            mod.YoutubeDL.assert_called_with({"quiet": True, "proxy": SOCKS_PROXY})
            create_youtube_dl({"proxy": ""}, ytdlp_mod=mod)  # an explicit choice wins
            mod.YoutubeDL.assert_called_with({"proxy": ""})
        with _proxy(""):
            create_youtube_dl({"quiet": True}, ytdlp_mod=mod)
            mod.YoutubeDL.assert_called_with({"quiet": True})

    def test_caption_client_uses_the_proxy(self):
        with _proxy(HTTP_PROXY):
            self.assertEqual(caption_api_options()["http_client"].proxies["https"], HTTP_PROXY)
        with _proxy(""):
            self.assertEqual(caption_api_options(), {})

    def test_direct_caption_fetch_uses_the_proxy(self):
        vtt = "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nhalo semua\n"
        ok = MagicMock(status_code=200, content=vtt.encode())
        limited = MagicMock(status_code=429, reason="Too Many Requests", headers={})
        with _proxy(HTTP_PROXY), patch("requests.get", side_effect=[limited, ok]) as get, \
                patch("urllib.request.urlopen") as direct:
            parsed = _fetch_subtitle_url_with_backoff("https://www.youtube.com/t", fmt="vtt", sleep_fn=lambda _s: None)
        self.assertEqual(parsed["segments"][0]["text"], "halo semua")
        self.assertEqual(get.call_count, 2)  # a 429 is still retried
        self.assertEqual(get.call_args.kwargs["proxies"]["https"], HTTP_PROXY)
        direct.assert_not_called()

    def test_thumbnail_request_uses_the_proxy(self):
        with _proxy(HTTP_PROXY), patch.object(app_module.requests, "get", side_effect=OSError) as get:
            app_module._download_thumbnail_file("https://i.ytimg.com/vi/x/hq.jpg", "unused", "x")
        self.assertEqual(get.call_args.kwargs["proxies"]["https"], HTTP_PROXY)

    def test_sections_refuse_a_socks_proxy(self):
        """ffmpeg ignores SOCKS, so cutting sections would connect directly."""
        with tempfile.TemporaryDirectory() as tmp, _proxy(SOCKS_PROXY), patch.object(downloader, "create_youtube_dl") as ydl:
            with self.assertRaisesRegex(RuntimeError, "SOCKS"):
                downloader.download_clip_sections("https://youtu.be/abcdefghijk", [(0, 5)], out_dir=tmp)
            ydl.assert_not_called()

    def test_blocked_dns_is_allowed_through_a_proxy(self):
        url = "https://www.tiktok.com/@a/video/1"
        with patch.object(app_module.socket, "getaddrinfo", side_effect=socket.gaierror("blocked")):
            with _proxy(""):
                self.assertIn("Could not reach", app_module.external_url_problem(url))
            with _proxy(HTTP_PROXY):
                self.assertIsNone(app_module.external_url_problem(url))
                # Unsupported hosts are still refused before DNS.
                self.assertIn("Only YouTube", app_module.external_url_problem("https://example.com/v"))


class TestProxySettings(unittest.TestCase):
    def test_save_mask_and_clear(self):
        client = TestClient(app_module.app)

        def save(value):
            return client.post("/api/settings", json={"network_proxy": value}).status_code

        with tempfile.TemporaryDirectory() as tmp, patch("luna.app.BASE_DIR", tmp), _proxy(""):
            self.assertEqual(save("not a proxy"), 400)
            self.assertEqual(save(HTTP_PROXY), 200)
            self.assertEqual(os.environ["LUNA_PROXY"], HTTP_PROXY)
            response = client.get("/api/settings")
            self.assertNotIn("secret", response.text)
            shown = response.json()["network_proxy"]
            self.assertEqual(shown, "http://me:****@127.0.0.1:8080")
            # Saving the masked value back keeps the password; editing it asks for the password again.
            self.assertEqual(save(shown), 200)
            self.assertEqual(save(shown.replace("8080", "9090")), 400)
            self.assertEqual(os.environ["LUNA_PROXY"], HTTP_PROXY)
            self.assertEqual(save(""), 200)
            self.assertEqual(os.environ["LUNA_PROXY"], "")


if __name__ == "__main__":
    unittest.main()
