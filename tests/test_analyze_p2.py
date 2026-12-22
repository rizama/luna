import io
import os
import shutil
import subprocess
import tempfile
import unittest
import wave
from unittest.mock import patch

from PIL import Image

from luna.analyze_routes import router as analyze_router  # noqa: F401
from luna.clipper import analyze_service, branding_assets, branding_postprocess
from tests.test_analyze_p0 import AnalyzeTestBase


def _png_bytes(width=64, height=32, color=(255, 0, 0, 255)):
    buf = io.BytesIO()
    Image.new("RGBA", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _wav_bytes(duration=0.25, rate=8000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(1)
        wf.setframerate(rate)
        wf.writeframes(b"\x80" * int(rate * duration))
    return buf.getvalue()


def _font_bytes():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "luna", "assets", "fonts", "Anton-Regular.ttf"), "rb") as fh:
        return fh.read()


class TestBrandingAssetsAPI(AnalyzeTestBase):
    def test_list_returns_six_bundled_fonts_with_real_files(self):
        res = self.client.get("/api/analyze/assets")
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertEqual(body["watermarks"], [])
        self.assertEqual(body["sfx"], [])
        bundled = [font for font in body["fonts"] if font.get("builtin")]
        self.assertEqual(len(bundled), 6)
        expected = {
            "bundled:anton",
            "bundled:bebas_neue",
            "bundled:montserrat_bold",
            "bundled:montserrat",
            "bundled:poppins_bold",
            "bundled:poppins_extrabold",
        }
        self.assertEqual({font["asset_id"] for font in bundled}, expected)
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for font in bundled:
            self.assertEqual(font["font_id"], font["asset_id"])
            self.assertTrue(font["url"].startswith("/assets/fonts/"))
            path = os.path.join(root, "luna", "assets", "fonts", os.path.basename(font["url"]))
            self.assertTrue(os.path.isfile(path), path)

    def test_upload_serve_delete_watermark_and_reject_bad_inputs(self):
        res = self.client.post(
            "/api/analyze/assets/watermark",
            params={"filename": "brand_logo.png"},
            content=_png_bytes(80, 40),
        )
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertTrue(body["asset_id"].startswith("wm_"))
        self.assertEqual(body["kind"], "watermark")
        self.assertEqual(body["filename"], "brand_logo.png")
        self.assertEqual(body["width"], 80)
        self.assertEqual(body["height"], 40)
        self.assertTrue(body["url"].endswith(f"/api/analyze/assets/watermark/{body['asset_id']}/file"))
        stored = os.path.join(
            self._tmp.name, "_analyses", "_assets", "watermarks", f"{body['asset_id']}.png"
        )
        self.assertTrue(os.path.isfile(stored))
        with Image.open(stored) as img:
            self.assertEqual(img.mode, "RGBA")
            self.assertEqual(img.size, (80, 40))

        served = self.client.get(body["url"])
        self.assertEqual(served.status_code, 200)
        self.assertEqual(served.headers.get("content-type"), "image/png")
        self.assertEqual(served.headers.get("x-content-type-options"), "nosniff")
        self.assertTrue(served.content.startswith(b"\x89PNG"))

        deleted = self.client.delete(f"/api/analyze/assets/watermark/{body['asset_id']}")
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(deleted.json(), {"ok": True})
        self.assertFalse(os.path.exists(stored))
        self.assertEqual(self.client.get(body["url"]).status_code, 404)

        cases = [
            ("logo.svg", b"<svg xmlns='http://www.w3.org/2000/svg'></svg>"),
            ("fake.png", b"not an image at all"),
            ("big.png", b"x" * (5 * 1024 * 1024 + 1)),
        ]
        for filename, payload in cases:
            res = self.client.post(
                "/api/analyze/assets/watermark",
                params={"filename": filename},
                content=payload,
            )
            self.assertEqual(res.status_code, 400, (filename, res.text))

    def test_upload_serve_range_delete_sfx_and_duration_limit(self):
        res = self.client.post(
            "/api/analyze/assets/sfx",
            params={"filename": "whoosh.wav"},
            content=_wav_bytes(0.25),
        )
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertTrue(body["asset_id"].startswith("sfx_"))
        self.assertEqual(body["kind"], "sfx")
        self.assertGreater(body["duration"], 0.1)
        self.assertLessEqual(body["duration"], 15.0)
        self.assertTrue(body["url"].endswith("/file"))

        ranged = self.client.get(body["url"], headers={"Range": "bytes=0-9"})
        self.assertEqual(ranged.status_code, 206)
        self.assertEqual(len(ranged.content), 10)
        self.assertIn("bytes 0-9/", ranged.headers.get("content-range", ""))
        self.assertEqual(ranged.headers.get("accept-ranges"), "bytes")
        self.assertEqual(ranged.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(ranged.headers.get("content-type"), "audio/wav")

        for filename, payload in [
            ("evil.exe", _wav_bytes(0.1)),
            ("fake.txt", b"hello"),
            ("fake.wav", b"not a wav file at all"),
            ("big.mp3", b"ID3" + b"x" * (5 * 1024 * 1024)),
        ]:
            bad = self.client.post(
                "/api/analyze/assets/sfx",
                params={"filename": filename},
                content=payload,
            )
            self.assertEqual(bad.status_code, 400, (filename, bad.text))

        with patch.object(branding_assets, "_probe_audio_duration", return_value=16.2):
            long_res = self.client.post(
                "/api/analyze/assets/sfx",
                params={"filename": "long.wav"},
                content=_wav_bytes(0.25),
            )
        self.assertEqual(long_res.status_code, 400)
        self.assertIn("15 seconds", long_res.json()["detail"])

        deleted = self.client.delete(f"/api/analyze/assets/sfx/{body['asset_id']}")
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(deleted.json(), {"ok": True})
        self.assertEqual(self.client.get(body["url"]).status_code, 404)

    def test_upload_font_serve_delete_and_reject_bundled_or_bad_format(self):
        res = self.client.post(
            "/api/analyze/assets/fonts",
            params={"filename": "Brand.ttf"},
            content=_font_bytes(),
        )
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertTrue(body["asset_id"].startswith("font_"))
        self.assertEqual(body["kind"], "font")
        self.assertEqual(body["filename"], "Brand.ttf")
        self.assertEqual(body["format"], "ttf")
        self.assertFalse(body["builtin"])
        self.assertTrue(body["name"])

        served = self.client.get(body["url"])
        self.assertEqual(served.status_code, 200)
        self.assertEqual(served.headers.get("content-type"), "font/ttf")
        self.assertEqual(served.headers.get("x-content-type-options"), "nosniff")
        self.assertGreater(len(served.content), 1000)

        custom_font_path = branding_assets.resolve_font_path(body["asset_id"])
        headline_png = os.path.join(self._tmp.name, "custom_headline.png")
        branding_postprocess.render_headline_png(
            "CUSTOM FONT",
            branding_postprocess.normalize_branding({"headline": {"enabled": True}})["headline"],
            1080,
            1920,
            headline_png,
            custom_font_path,
        )
        self.assertTrue(os.path.isfile(headline_png))
        subtitle_cfg = branding_postprocess.normalize_branding({"subtitle": {"enabled": True}})["subtitle"]
        sub_files = branding_postprocess.render_custom_subtitle_cues(
            [{"start": 0.0, "end": 1.0, "text": "CUSTOM FONT SUBTITLE"}],
            subtitle_cfg,
            1080,
            1920,
            os.path.join(self._tmp.name, "custom_cues"),
            custom_font_path,
        )
        self.assertEqual(len(sub_files), 1)
        self.assertTrue(os.path.isfile(sub_files[0][2]))

        listing = self.client.get("/api/analyze/assets").json()
        custom = [f for f in listing["fonts"] if not f.get("builtin")]
        self.assertEqual([f["asset_id"] for f in custom], [body["asset_id"]])

        for filename, payload, text in [
            ("Brand.woff2", b"wOF2fake", "Unsupported font format"),
            ("Bad.ttf", b"not a font", "Invalid or corrupted font"),
            ("Empty.ttf", b"", "empty"),
        ]:
            bad = self.client.post(
                "/api/analyze/assets/fonts",
                params={"filename": filename},
                content=payload,
            )
            self.assertEqual(bad.status_code, 400, (filename, bad.text))
            self.assertIn(text.lower(), bad.json()["detail"].lower())

        bundled_delete = self.client.delete("/api/analyze/assets/fonts/bundled:anton")
        self.assertEqual(bundled_delete.status_code, 400)
        self.assertIn("bundled", bundled_delete.json()["detail"].lower())

        deleted = self.client.delete(f"/api/analyze/assets/fonts/{body['asset_id']}")
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(deleted.json(), {"ok": True})
        self.assertEqual(self.client.get(body["url"]).status_code, 404)

    def test_asset_ids_and_traversal_are_rejected(self):
        self.assertEqual(
            self.client.get("/api/analyze/assets/watermark/bad!/file").status_code, 400
        )
        self.assertEqual(
            self.client.delete("/api/analyze/assets/watermark/not-valid-id").status_code, 400
        )
        self.assertEqual(
            self.client.get("/api/analyze/assets/bogus/wm_12345678/file").status_code, 400
        )


class TestBrandingPostprocess(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name

    def _headline_cfg(self, **overrides):
        raw = {
            "enabled": True,
            "prefix": "🔥 ",
            "suffix": "",
            "duration_mode": "5s",
            "font_id": "bundled:poppins_extrabold",
            "font_size": 48,
            "text_case": "uppercase",
            "pos_x": 50,
            "pos_y": 14,
            "bg_style": "pill_dark",
            "clip_titles": {"clip_1": "Custom Hook Override"},
        }
        raw.update(overrides)
        return branding_postprocess.normalize_branding({"headline": raw})

    def test_render_headline_png_real_pillow_emoji_wrap_and_case(self):
        cfg = self._headline_cfg()
        composed = branding_postprocess.compose_headline_text("don't stop believing", cfg["headline"])
        self.assertEqual(composed, "🔥 DON'T STOP BELIEVING")
        out_path = os.path.join(self.tmp, "headline.png")
        font_path = branding_assets.resolve_font_path("bundled:poppins_extrabold")
        branding_postprocess.render_headline_png(
            composed, cfg["headline"], 1080, 1920, out_path, font_path
        )
        with Image.open(out_path) as img:
            self.assertEqual(img.mode, "RGBA")
            self.assertLessEqual(img.width, 1080)
            self.assertGreater(img.width, 20)
            self.assertGreater(img.height, 20)
            self.assertIsNotNone(img.getbbox())

        long_cfg = self._headline_cfg(prefix="", suffix="", text_case="original", font_size=96)
        long_text = "word " * 80
        long_path = os.path.join(self.tmp, "long_headline.png")
        branding_postprocess.render_headline_png(
            long_text, long_cfg["headline"], 1080, 1920, long_path, font_path
        )
        with Image.open(long_path) as img:
            self.assertLessEqual(img.width, 1080)
            self.assertLessEqual(img.height, 560)

    def test_headline_duration_enables_in_filtergraph(self):
        font_path = branding_assets.resolve_font_path("bundled:poppins_extrabold")
        video = os.path.join(self.tmp, "src.mp4")
        with open(video, "wb") as fh:
            fh.write(b"fake")
        checks = [
            ("5s", 8.0, "enable='between(t,0.000,5.000)'"),
            ("10s", 20.0, "enable='between(t,0.000,10.000)'"),
            ("entire", 8.0, None),
        ]
        for mode, duration, expected in checks:
            cfg = self._headline_cfg(duration_mode=mode, text_case="original", prefix="")
            out_path = os.path.join(self.tmp, f"out_{mode}.mp4")
            captured = {}

            def fake_run(cmd, timeout=None, cancel_event=None):
                captured["cmd"] = cmd
                with open(cmd[-1], "wb") as fh:
                    fh.write(b"out")

            with (
                patch.object(branding_postprocess, "_run_ffmpeg", side_effect=fake_run),
                patch.object(branding_postprocess, "_probe_has_audio", return_value=False),
                patch.object(branding_postprocess, "_get_encoder_flags", return_value=["-c:v", "libx264"]),
                patch.object(branding_postprocess, "_probe_frame_size", return_value=(1080, 1920)),
            ):
                branding_postprocess.apply_branding_postprocess(
                    video,
                    out_path,
                    cfg,
                    title="Hello",
                    clip_duration=duration,
                    has_audio=False,
                    font_resolver=lambda _fid: font_path,
                )
            cmd = captured["cmd"]
            graph = cmd[cmd.index("-filter_complex") + 1]
            self.assertIn("overlay=", graph)
            if expected is None:
                self.assertNotIn("enable='between(t,", graph)
            else:
                self.assertIn(expected, graph)

    def test_compose_headline_merged_and_clip_override(self):
        cfg = self._headline_cfg(text_case="uppercase", prefix="WAIT: ", suffix="!")
        self.assertEqual(
            branding_postprocess.compose_headline_text("Custom Hook Override", cfg["headline"]),
            "WAIT: CUSTOM HOOK OVERRIDE!",
        )
        self.assertEqual(
            branding_postprocess.compose_headline_text("Best Moments", cfg["headline"]),
            "WAIT: BEST MOMENTS!",
        )

    def test_watermark_scale_opacity_text_and_all_positions(self):
        logo = os.path.join(self.tmp, "logo.png")
        Image.new("RGBA", (512, 256), (255, 0, 0, 255)).save(logo)
        cfg = branding_postprocess.normalize_branding({
            "watermark": {
                "enabled": True,
                "mode": "image",
                "asset_id": "wm_12345678",
                "scale_pct": 20,
                "opacity_pct": 50,
            }
        })
        out_path = os.path.join(self.tmp, "wm.png")
        branding_postprocess.render_watermark_png(
            cfg["watermark"], 1080, 1920, out_path, logo_path=logo
        )
        with Image.open(out_path) as img:
            self.assertEqual(img.mode, "RGBA")
            self.assertAlmostEqual(img.width, 216, delta=1)
            alpha_max = img.getchannel("A").getextrema()[1]
            self.assertLessEqual(alpha_max, 127)
            w, h = img.size

        presets = [
            "top_left", "top_center", "top_right",
            "middle_left", "center", "middle_right",
            "bottom_left", "bottom_center", "bottom_right",
        ]
        for preset in presets:
            wm = dict(cfg["watermark"], preset=preset)
            x, y = branding_postprocess.watermark_xy(w, h, wm, 1080, 1920)
            self.assertGreaterEqual(x, 0)
            self.assertGreaterEqual(y, 0)
            self.assertLessEqual(x, 1080 - w)
            self.assertLessEqual(y, 1920 - h)
        for pos_x, pos_y in [(0, 0), (100, 100), (50, 50)]:
            wm = dict(cfg["watermark"], preset="custom", pos_x=pos_x, pos_y=pos_y)
            x, y = branding_postprocess.watermark_xy(w, h, wm, 1080, 1920)
            self.assertGreaterEqual(x, 0)
            self.assertGreaterEqual(y, 0)
            self.assertLessEqual(x, 1080 - w)
            self.assertLessEqual(y, 1920 - h)

        text_cfg = branding_postprocess.normalize_branding({
            "watermark": {
                "enabled": True,
                "mode": "text",
                "text": "@luna_handle",
                "font_id": "bundled:montserrat_bold",
                "opacity_pct": 70,
            }
        })
        text_out = os.path.join(self.tmp, "wm_text.png")
        branding_postprocess.render_watermark_png(
            text_cfg["watermark"],
            1080,
            1920,
            text_out,
            font_path=branding_assets.resolve_font_path("bundled:montserrat_bold"),
        )
        with Image.open(text_out) as img:
            self.assertEqual(img.mode, "RGBA")
            self.assertIsNotNone(img.getbbox())

    def test_audio_filtergraphs_voice_boost_sfx_and_silent_fallback(self):
        parts, label, _ = branding_postprocess.build_audio_filtergraph(
            {"voice_volume_pct": 180}, has_audio=True, sfx_input_index=2, clip_duration=12.0
        )
        graph = ";".join(parts)
        self.assertEqual(label, "base")
        self.assertIn("volume=1.80", graph)
        self.assertIn("alimiter=limit=0.95:attack=5:release=50", graph)

        parts, label, _ = branding_postprocess.build_audio_filtergraph(
            {"voice_volume_pct": 0}, has_audio=True, sfx_input_index=2, clip_duration=12.0
        )
        self.assertEqual(label, "base")
        self.assertIn("volume=0.00", ";".join(parts))

        parts, label, needs_sfx = branding_postprocess.build_audio_filtergraph(
            {"voice_volume_pct": 100, "hook_sfx_enabled": True, "hook_sfx_volume_pct": 120},
            has_audio=True,
            sfx_input_index=4,
            clip_duration=20.0,
        )
        graph = ";".join(parts)
        self.assertEqual(label, "aud")
        self.assertTrue(needs_sfx)
        self.assertIn("[4:a]atrim=start=0:end=15.000", graph)
        self.assertIn("volume=1.20", graph)
        self.assertIn("amix=inputs=2:duration=first:dropout_transition=0:normalize=0", graph)
        self.assertIn("alimiter=limit=0.95", graph)

        parts, label, _ = branding_postprocess.build_audio_filtergraph(
            {"voice_volume_pct": 100, "hook_sfx_enabled": True, "hook_sfx_volume_pct": 100},
            has_audio=False,
            sfx_input_index=2,
            clip_duration=8.0,
        )
        graph = ";".join(parts)
        self.assertEqual(label, "aud")
        self.assertIn("anullsrc=r=48000:cl=stereo", graph)
        self.assertIn("atrim=start=0:end=8.000", graph)

        parts, label, _ = branding_postprocess.build_audio_filtergraph(
            {"voice_volume_pct": 150},
            has_audio=False,
            sfx_input_index=2,
            clip_duration=8.0,
        )
        self.assertEqual(label, None)
        self.assertEqual(parts, [])

    def test_subtitle_cases_offset_rebase_and_overlay_script_threshold(self):
        self.assertEqual(
            branding_postprocess.apply_text_case("don't stop believing", "capitalize"),
            "Don't Stop Believing",
        )
        self.assertEqual(branding_postprocess.apply_text_case("Don't", "lowercase"), "don't")

        cfg = branding_postprocess.normalize_branding({
            "subtitle": {"enabled": True, "offset_seconds": -0.35, "text_case": "capitalize"}
        })["subtitle"]
        segments = [
            {"start": 10.0, "end": 12.0, "text": "don't stop"},
            {"start": 12.0, "end": 15.0, "text": "believing"},
            {"start": 15.0, "end": 15.2, "text": "drop me"},
            {"start": 16.0, "end": 17.0, "text": "last cue"},
        ]
        cues = branding_postprocess.build_subtitle_cues(segments, [(10.0, 17.0)], [7.0], cfg)
        self.assertEqual(cues[0]["start"], 0.0)
        self.assertEqual(cues[0]["end"], 1.65)
        self.assertEqual(cues[0]["text"], "Don't Stop")
        self.assertEqual(cues[1]["start"], 1.65)
        self.assertEqual(cues[1]["end"], 4.65)
        self.assertEqual(cues[-1]["start"], 5.65)
        self.assertTrue(all(c["end"] > c["start"] + 0.05 for c in cues))
        for current, following in zip(cues, cues[1:]):
            self.assertLessEqual(current["end"], following["start"])
        self.assertFalse(any("drop me" in c["text"] for c in cues))

        merged_cfg = branding_postprocess.normalize_branding({
            "subtitle": {"enabled": True, "offset_seconds": 0.0}
        })["subtitle"]
        merged = branding_postprocess.build_subtitle_cues(
            [
                {"start": 10.0, "end": 11.0, "text": "first"},
                {"start": 20.0, "end": 21.0, "text": "second"},
            ],
            [(10.0, 15.0), (20.0, 25.0)],
            [3.0, 4.0],
            merged_cfg,
        )
        self.assertEqual(merged[0], {"start": 0.0, "end": 1.0, "text": "first"})
        self.assertEqual(merged[1], {"start": 3.0, "end": 4.0, "text": "second"})

        font_path = branding_assets.resolve_font_path("bundled:montserrat_bold")
        rendered = branding_postprocess.render_custom_subtitle_cues(
            cues, cfg, 1080, 1920, os.path.join(self.tmp, "cues"), font_path
        )
        self.assertTrue(rendered)
        for _, _, path in rendered:
            self.assertTrue(os.path.isfile(path))
            with Image.open(path) as img:
                self.assertEqual(img.mode, "RGBA")
                self.assertIsNotNone(img.getbbox())

        video = os.path.join(self.tmp, "src.mp4")
        with open(video, "wb") as fh:
            fh.write(b"fake")
        many_segments = [
            {"start": i * 0.5, "end": i * 0.5 + 0.45, "text": f"cue {i}"}
            for i in range(41)
        ]
        many_cfg = branding_postprocess.normalize_branding({
            "subtitle": {"enabled": True, "offset_seconds": 0.0, "font_size": 30}
        })
        captured = {}

        def fake_run(cmd, timeout=None, cancel_event=None):
            captured["cmd"] = cmd
            if "-filter_complex_script" in cmd:
                script = cmd[cmd.index("-filter_complex_script") + 1]
                with open(script, "r", encoding="utf-8") as fh:
                    captured["graph"] = fh.read()
            else:
                captured["graph"] = cmd[cmd.index("-filter_complex") + 1]
            with open(cmd[-1], "wb") as fh:
                fh.write(b"out")

        out_path = os.path.join(self.tmp, "many.mp4")
        with (
            patch.object(branding_postprocess, "_run_ffmpeg", side_effect=fake_run),
            patch.object(branding_postprocess, "_probe_has_audio", return_value=False),
            patch.object(branding_postprocess, "_get_encoder_flags", return_value=["-c:v", "libx264"]),
            patch.object(branding_postprocess, "_probe_frame_size", return_value=(1080, 1920)),
        ):
            result = branding_postprocess.apply_branding_postprocess(
                video,
                out_path,
                many_cfg,
                clip_duration=25.0,
                transcript_segments=many_segments,
                has_audio=False,
                font_resolver=lambda _fid: font_path,
            )
        cmd = captured["cmd"]
        self.assertIn("-filter_complex_script", cmd)
        self.assertNotIn("-filter_complex", cmd)
        self.assertTrue(result["used_filter_script"])
        self.assertGreaterEqual(captured["graph"].count("overlay="), 41)

    def test_filename_sanitization_and_patterns(self):
        self.assertEqual(branding_postprocess.sanitize_filename_part("../../etc/"), "etc")
        self.assertEqual(
            branding_postprocess.sanitize_filename_part('bad:name*?"<>|\x00'),
            "badname",
        )
        self.assertEqual(
            branding_postprocess.build_individual_filename(
                1, "Hook Title", {"prefix": "EP12_", "suffix": "_ig"}
            ),
            "EP12_01_Hook_Title_ig.mp4",
        )
        self.assertEqual(
            branding_postprocess.build_individual_filename(
                2, "Second Clip", {"prefix": "EP12_", "suffix": "_ig"}
            ),
            "EP12_02_Second_Clip_ig.mp4",
        )
        self.assertEqual(
            branding_postprocess.build_merged_filename(
                "Best Moments", {"prefix": "YT_", "suffix": "_v2"}
            ),
            "YT_Best_Moments_v2.mp4",
        )
        dangerous = branding_postprocess.build_merged_filename(
            "Best Moments", {"prefix": "../../etc/", "suffix": "/../x"}
        )
        self.assertNotIn("/", dangerous)
        self.assertNotIn("\\", dangerous)
        self.assertNotIn("..", dangerous)
        self.assertEqual(os.path.basename(dangerous), dangerous)
        long_name = branding_postprocess.build_merged_filename(
            "A" * 200, {"prefix": "P" * 40, "suffix": "S" * 40}
        )
        self.assertLessEqual(len(os.path.splitext(long_name)[0]), 120)
        self.assertTrue(long_name.endswith(".mp4"))


class TestBrandingRenderAPI(AnalyzeTestBase):
    def _setup_analysis(self):
        upload_id = "abcdef123456"
        up_dir = os.path.join(self._tmp.name, "_uploads", upload_id)
        os.makedirs(up_dir, exist_ok=True)
        path = os.path.join(up_dir, "sample.mp4")
        with open(path, "wb") as fh:
            fh.write(b"fake-video-bytes")
        aid = "cccccccccccc"
        clips = [
            {
                "clip_id": "clip_1", "title": "Hook Title", "start": 10.0, "end": 22.0,
                "original_start": 10.0, "original_end": 22.0, "duration": 12.0,
                "hook_time": 10.0, "score": 90, "reason": "First", "transcript_text": "",
                "key_quotes": [], "marked": False,
            },
            {
                "clip_id": "clip_2", "title": "Second Clip", "start": 40.0, "end": 55.0,
                "original_start": 40.0, "original_end": 55.0, "duration": 15.0,
                "hook_time": 40.0, "score": 80, "reason": "Second", "transcript_text": "",
                "key_quotes": [], "marked": False,
            },
        ]
        transcript = [
            {"index": 0, "start": 10.2, "end": 12.0, "text": "don't stop believing"},
            {"index": 1, "start": 12.0, "end": 14.0, "text": "second line here"},
            {"index": 2, "start": 40.2, "end": 42.0, "text": "merged cue text"},
        ]
        analyze_service.save_analysis({
            "analysis_id": aid,
            "source_type": "local",
            "local_video_id": upload_id,
            "local_video_url": f"/api/analyze/{aid}/source",
            "video_title": "sample",
            "channel": "",
            "duration": 120.0,
            "analysis_range": None,
            "transcript_source": "whisper",
            "heatmap": [],
            "transcript": transcript,
            "clips": clips,
            "created_at": "2026-12-22T00:00:00.000Z",
            "updated_at": "2026-12-22T00:00:00.000Z",
        })
        return aid, upload_id, path

    def _fake_crop_factory(self, captured):
        def fake_crop(source_path, highlights, **kwargs):
            captured["crop_kwargs"] = kwargs
            captured["highlights"] = highlights
            out = []
            for idx, hl in enumerate(highlights):
                out_path = os.path.join(kwargs["out_dir"], f"short_{idx:02d}.mp4")
                with open(out_path, "wb") as fh:
                    fh.write(f"rendered-{idx}".encode())
                out.append({
                    **hl,
                    "clip_url": out_path,
                    "start_time": hl["start_time"],
                    "end_time": hl["end_time"],
                })
            return out
        return fake_crop

    def _upload_assets(self):
        wm = self.client.post(
            "/api/analyze/assets/watermark",
            params={"filename": "logo.png"},
            content=_png_bytes(96, 48),
        )
        self.assertEqual(wm.status_code, 200, wm.text)
        sfx = self.client.post(
            "/api/analyze/assets/sfx",
            params={"filename": "hook.wav"},
            content=_wav_bytes(0.2),
        )
        self.assertEqual(sfx.status_code, 200, sfx.text)
        return wm.json()["asset_id"], sfx.json()["asset_id"]

    def test_render_without_branding_keeps_legacy_behavior(self):
        aid, _upload_id, path = self._setup_analysis()
        captured = {}

        def fake_save(**kwargs):
            item = kwargs["files_to_save"][0]
            return {
                "project_id": "proj_legacy",
                "files": [{"filename": os.path.basename(item["file_path"]), "url": "/media-vault/x.mp4"}],
            }

        with (
            patch("luna.app._safe_local_upload_path", return_value=path),
            patch.object(analyze_service, "crop_highlights_local", side_effect=self._fake_crop_factory(captured)),
            patch.object(branding_postprocess, "apply_branding_postprocess") as mock_apply,
            patch("luna.app._save_project_to_vault", side_effect=fake_save),
        ):
            res = self.client.post(f"/api/analyze/{aid}/render-selected", json={"clip_ids": ["clip_1"]})
            self.assertEqual(res.status_code, 200, res.text)
            job = self.wait_render_job(res.json()["job_id"])
        self.assertEqual(job["status"], "completed", job)
        self.assertFalse(job["branding_applied"])
        mock_apply.assert_not_called()
        self.assertIsInstance(captured["crop_kwargs"]["transcript_segments"], list)
        self.assertEqual(job["results"][0]["filename"], "short_00.mp4")

    def test_subtitle_disabled_bypasses_default_burn_and_sets_burned_false(self):
        aid, _upload_id, path = self._setup_analysis()
        captured = {}

        def fake_save(**kwargs):
            captured["vault_kwargs"] = kwargs
            item = kwargs["files_to_save"][0]
            return {
                "project_id": "proj_nosub",
                "files": [{"filename": os.path.basename(item["file_path"]), "url": "/media-vault/nosub.mp4"}],
            }

        def fake_run(cmd, timeout=None, cancel_event=None):
            captured["cmd"] = cmd
            with open(cmd[-1], "wb") as fh:
                fh.write(b"out")

        with (
            patch("luna.app._safe_local_upload_path", return_value=path),
            patch.object(analyze_service, "crop_highlights_local", side_effect=self._fake_crop_factory(captured)),
            patch.object(branding_postprocess, "render_custom_subtitle_cues") as mock_sub,
            patch.object(branding_postprocess, "_run_ffmpeg", side_effect=fake_run),
            patch.object(branding_postprocess, "_probe_has_audio", return_value=False),
            patch.object(branding_postprocess, "_get_encoder_flags", return_value=["-c:v", "libx264"]),
            patch.object(branding_postprocess, "_probe_frame_size", return_value=(1080, 1920)),
            patch("luna.app._save_project_to_vault", side_effect=fake_save),
        ):
            res = self.client.post(f"/api/analyze/{aid}/render-selected", json={
                "clip_ids": ["clip_1"],
                "branding": {"subtitle": {"enabled": False}},
            })
            self.assertEqual(res.status_code, 200, res.text)
            job = self.wait_render_job(res.json()["job_id"])
        self.assertEqual(job["status"], "completed", job)
        self.assertTrue(job["branding_applied"])
        self.assertIsNone(captured["crop_kwargs"]["transcript_segments"])
        mock_sub.assert_not_called()
        files = captured["vault_kwargs"]["files_to_save"]
        self.assertFalse(files[0]["burned_captions"])
        self.assertFalse(captured["vault_kwargs"]["burn_captions"])

    def test_individual_render_branding_prefix_suffix_override_and_assets(self):
        aid, _upload_id, path = self._setup_analysis()
        wm_id, sfx_id = self._upload_assets()
        captured = {}
        apply_calls = []

        def fake_apply(video_path, out_path, cfg, **kwargs):
            apply_calls.append({"video": video_path, "cfg": cfg, "kwargs": kwargs})
            with open(out_path, "wb") as fh:
                fh.write(b"branded")
            return {"branding_applied": True, "burned_captions": True}

        def fake_save(**kwargs):
            captured["vault_kwargs"] = kwargs
            files = [
                {
                    "filename": os.path.basename(item["file_path"]),
                    "url": f"/media-vault/AI-Clips/Picks/{os.path.basename(item['file_path'])}",
                }
                for item in kwargs["files_to_save"]
            ]
            return {"project_id": "proj_p2", "files": files}

        branding = {
            "headline": {
                "enabled": True,
                "prefix": "🔥 ",
                "suffix": "",
                "text_case": "uppercase",
                "clip_titles": {"clip_1": "Custom Hook Override"},
            },
            "watermark": {
                "enabled": True,
                "mode": "image",
                "asset_id": wm_id,
                "scale_pct": 20,
                "opacity_pct": 70,
            },
            "audio": {
                "voice_volume_pct": 150,
                "hook_sfx_enabled": True,
                "hook_sfx_asset_id": sfx_id,
                "hook_sfx_volume_pct": 100,
            },
            "subtitle": {
                "enabled": True,
                "offset_seconds": -0.1,
                "text_case": "capitalize",
            },
            "filename": {"prefix": "EP12_", "suffix": "_ig"},
        }
        with (
            patch("luna.app._safe_local_upload_path", return_value=path),
            patch.object(analyze_service, "crop_highlights_local", side_effect=self._fake_crop_factory(captured)),
            patch.object(branding_postprocess, "apply_branding_postprocess", side_effect=fake_apply),
            patch("luna.app._save_project_to_vault", side_effect=fake_save),
        ):
            res = self.client.post(f"/api/analyze/{aid}/render-selected", json={
                "clip_ids": ["clip_1", "clip_2"],
                "branding": branding,
            })
            self.assertEqual(res.status_code, 200, res.text)
            job = self.wait_render_job(res.json()["job_id"])

        self.assertEqual(job["status"], "completed", job)
        self.assertTrue(job["branding_applied"])
        self.assertIsNone(captured["crop_kwargs"]["transcript_segments"])
        self.assertEqual(len(apply_calls), 2)
        self.assertEqual(apply_calls[0]["kwargs"]["title"], "Custom Hook Override")
        self.assertEqual(apply_calls[1]["kwargs"]["title"], "Second Clip")
        self.assertEqual(apply_calls[0]["kwargs"]["mode"], "individual")
        self.assertEqual(apply_calls[0]["cfg"]["filename"], {"prefix": "EP12_", "suffix": "_ig"})
        self.assertTrue(apply_calls[0]["kwargs"]["logo_path"].endswith(".png"))
        self.assertTrue(apply_calls[0]["kwargs"]["sfx_path"].endswith(".wav"))
        self.assertTrue(apply_calls[0]["kwargs"]["transcript_segments"])

        self.assertEqual(
            [r["filename"] for r in job["results"]],
            ["EP12_01_Hook_Title_ig.mp4", "EP12_02_Second_Clip_ig.mp4"],
        )
        self.assertEqual([r["title"] for r in job["results"]], ["Hook Title", "Second Clip"])
        self.assertEqual(job["results"][0]["url"], "/media-vault/AI-Clips/Picks/EP12_01_Hook_Title_ig.mp4")
        files = captured["vault_kwargs"]["files_to_save"]
        self.assertEqual(len(files), 2)
        self.assertTrue(all(item["burned_captions"] is True for item in files))
        self.assertTrue(captured["vault_kwargs"]["burn_captions"])
        render_dir = os.path.join(self._tmp.name, "_analyses", aid, "renders", job["job_id"])
        self.assertEqual(
            sorted(name for name in os.listdir(render_dir) if not name.startswith("_")),
            ["EP12_01_Hook_Title_ig.mp4", "EP12_02_Second_Clip_ig.mp4"],
        )

    def test_merged_render_branding_rebases_subtitles_and_names_output(self):
        aid, _upload_id, path = self._setup_analysis()
        captured = {}
        apply_calls = []

        def fake_concat(clip_paths, out_path):
            captured["concat_paths"] = list(clip_paths)
            with open(out_path, "wb") as fh:
                fh.write(b"merged-clean")
            return out_path

        def fake_apply(video_path, out_path, cfg, **kwargs):
            apply_calls.append({"video": video_path, "cfg": cfg, "kwargs": kwargs})
            with open(out_path, "wb") as fh:
                fh.write(b"merged-branded")
            return {"branding_applied": True, "burned_captions": True}

        def fake_save(**kwargs):
            captured["vault_kwargs"] = kwargs
            item = kwargs["files_to_save"][0]
            return {
                "project_id": "proj_merged_p2",
                "files": [{"filename": os.path.basename(item["file_path"]), "url": "/media-vault/YT_Best_Moments_v2.mp4"}],
            }

        branding = {
            "headline": {"enabled": True, "text_case": "original"},
            "watermark": {"enabled": True, "mode": "text", "text": "@handle"},
            "audio": {"voice_volume_pct": 150, "hook_sfx_enabled": False},
            "subtitle": {"enabled": True, "offset_seconds": -0.15},
            "filename": {"prefix": "YT_", "suffix": "_v2"},
        }
        with (
            patch("luna.app._safe_local_upload_path", return_value=path),
            patch.object(analyze_service, "crop_highlights_local", side_effect=self._fake_crop_factory(captured)),
            patch.object(analyze_service, "_concat_rendered_clips", side_effect=fake_concat),
            patch.object(analyze_service, "_probe_stream_duration_s", return_value=0.0),
            patch.object(branding_postprocess, "apply_branding_postprocess", side_effect=fake_apply),
            patch("luna.app._save_project_to_vault", side_effect=fake_save),
        ):
            res = self.client.post(f"/api/analyze/{aid}/render-selected", json={
                "clip_ids": ["clip_2", "clip_1"],
                "render_mode": "merged",
                "compilation_title": "Best Moments",
                "branding": branding,
            })
            self.assertEqual(res.status_code, 200, res.text)
            job = self.wait_render_job(res.json()["job_id"])

        self.assertEqual(job["status"], "completed", job)
        self.assertTrue(job["branding_applied"])
        self.assertIsNone(captured["crop_kwargs"]["transcript_segments"])
        self.assertEqual([h["start_time"] for h in captured["highlights"]], [40.0, 10.0])
        self.assertEqual(len(apply_calls), 1)
        call = apply_calls[0]
        self.assertEqual(call["kwargs"]["mode"], "merged")
        self.assertEqual(call["kwargs"]["title"], "Best Moments")
        self.assertEqual(call["kwargs"]["clip_duration"], 27.0)
        spans = call["kwargs"]["subtitle_spans"]
        self.assertEqual([s["duration"] for s in spans], [15.0, 12.0])
        self.assertEqual([s["start"] for s in spans], [40.0, 10.0])
        self.assertTrue(call["kwargs"]["transcript_segments"])
        result = job["results"][0]
        self.assertEqual(result["clip_id"], "merged")
        self.assertEqual(result["merged_clip_ids"], ["clip_2", "clip_1"])
        self.assertEqual(result["title"], "Best Moments")
        self.assertEqual(result["filename"], "YT_Best_Moments_v2.mp4")
        self.assertEqual(result["url"], "/media-vault/YT_Best_Moments_v2.mp4")
        files = captured["vault_kwargs"]["files_to_save"]
        self.assertTrue(files[0]["burned_captions"])
        self.assertTrue(captured["vault_kwargs"]["burn_captions"])
        render_dir = os.path.join(self._tmp.name, "_analyses", aid, "renders", job["job_id"])
        self.assertEqual(
            sorted(name for name in os.listdir(render_dir) if not name.startswith("_")),
            ["YT_Best_Moments_v2.mp4"],
        )
        self.assertFalse(any(name.startswith(".merge_") or name.startswith(".brand_") for name in os.listdir(render_dir)))

    def test_dangerous_filename_prefix_stays_inside_render_root(self):
        aid, _upload_id, path = self._setup_analysis()
        captured = {}

        def fake_save(**kwargs):
            item = kwargs["files_to_save"][0]
            return {
                "project_id": "proj_traversal",
                "files": [{"filename": os.path.basename(item["file_path"]), "url": "/media-vault/x.mp4"}],
            }

        with (
            patch("luna.app._safe_local_upload_path", return_value=path),
            patch.object(analyze_service, "crop_highlights_local", side_effect=self._fake_crop_factory(captured)),
            patch("luna.app._save_project_to_vault", side_effect=fake_save),
        ):
            res = self.client.post(f"/api/analyze/{aid}/render-selected", json={
                "clip_ids": ["clip_1"],
                "branding": {"filename": {"prefix": "../../etc/", "suffix": "_ig"}},
            })
            self.assertEqual(res.status_code, 200, res.text)
            job = self.wait_render_job(res.json()["job_id"])
        self.assertEqual(job["status"], "completed", job)
        result = job["results"][0]
        self.assertEqual(result["filename"], "etc01_Hook_Title_ig.mp4")
        self.assertEqual(os.path.basename(result["filename"]), result["filename"])
        self.assertNotIn("/", result["filename"])
        render_dir = os.path.join(self._tmp.name, "_analyses", aid, "renders", job["job_id"])
        self.assertTrue(os.path.isfile(os.path.join(render_dir, result["filename"])))
        self.assertFalse(os.path.exists(os.path.join(self._tmp.name, "_analyses", aid, "etc")))

    def test_branding_validation_rejects_bad_payloads_before_job(self):
        aid, _upload_id, _path = self._setup_analysis()
        cases = [
            {"headline": {"font_size": 10}},
            {"headline": {"pos_x": 101}},
            {"headline": {"duration_mode": "weird"}},
            {"headline": {"text_case": "weird"}},
            {"headline": {"bg_style": "weird"}},
            {"watermark": {"enabled": True, "mode": "text", "text": "   "}},
            {"watermark": {"enabled": True, "mode": "image"}},
            {"watermark": {"enabled": True, "mode": "image", "asset_id": "bad!"}},
            {"watermark": {"enabled": True, "mode": "image", "asset_id": "wm_deadbeef1234"}},
            {"audio": {"voice_volume_pct": 201}},
            {"audio": {"voice_volume_pct": True}},
            {"audio": {"hook_sfx_enabled": True}},
            {"audio": {"hook_sfx_enabled": True, "hook_sfx_asset_id": "sfx_deadbeef1234"}},
            {"audio": {"hook_sfx_volume_pct": 151}},
            {"subtitle": {"offset_seconds": 2.5}},
            {"subtitle": {"font_size": 10}},
            {"subtitle": {"pos_y": 99}},
            {"subtitle": {"text_case": "weird"}},
            {"subtitle": {"font_id": "bundled:does_not_exist"}},
        ]
        for branding in cases:
            res = self.client.post(f"/api/analyze/{aid}/render-selected", json={
                "clip_ids": ["clip_1"],
                "branding": branding,
            })
            self.assertIn(res.status_code, (400, 404), (branding, res.text))
        non_object = self.client.post(f"/api/analyze/{aid}/render-selected", json={
            "clip_ids": ["clip_1"],
            "branding": "not-an-object",
        })
        self.assertEqual(non_object.status_code, 400)
        self.assertEqual(self.client.get("/api/analyze/render-jobs/missing").status_code, 404)


class TestBrandingFFmpegSmoke(unittest.TestCase):
    def test_real_ffmpeg_smoke_when_available(self):
        ffmpeg = shutil.which("ffmpeg")
        ffprobe = shutil.which("ffprobe")
        if not ffmpeg or not ffprobe:
            self.skipTest("ffmpeg/ffprobe not available")
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        src = os.path.join(tmp, "src.mp4")
        subprocess.run(
            [
                ffmpeg, "-y", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=size=180x320:rate=24:duration=1.2",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1.2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", src,
            ],
            check=True, capture_output=True, text=True, timeout=60,
        )
        logo = os.path.join(tmp, "logo.png")
        Image.new("RGBA", (64, 32), (255, 0, 0, 255)).save(logo)
        sfx = os.path.join(tmp, "sfx.wav")
        with wave.open(sfx, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(48000)
            frames = b"\x00\x00" * int(48000 * 0.25)
            wf.writeframes(frames)
        cfg = branding_postprocess.normalize_branding({
            "headline": {"enabled": True, "prefix": "🔥 ", "duration_mode": "5s"},
            "watermark": {
                "enabled": True, "mode": "image", "asset_id": "wm_12345678",
                "scale_pct": 20, "opacity_pct": 70,
            },
            "audio": {
                "voice_volume_pct": 150, "hook_sfx_enabled": True,
                "hook_sfx_asset_id": "sfx_12345678", "hook_sfx_volume_pct": 100,
            },
            "subtitle": {"enabled": True, "offset_seconds": -0.1, "text_case": "capitalize"},
        })
        out_path = os.path.join(tmp, "out.mp4")
        font_path = branding_assets.resolve_font_path("bundled:poppins_extrabold")
        result = branding_postprocess.apply_branding_postprocess(
            src,
            out_path,
            cfg,
            title="Smoke Test",
            clip_start=0.0,
            clip_end=1.2,
            clip_duration=1.2,
            transcript_segments=[{"start": 0.2, "end": 1.0, "text": "don't stop"}],
            frame_w=180,
            frame_h=320,
            logo_path=logo,
            sfx_path=sfx,
            font_resolver=lambda _fid: font_path,
        )
        self.assertTrue(result["branding_applied"])
        self.assertTrue(result["burned_captions"])
        self.assertGreater(os.path.getsize(out_path), 1000)
        probe = subprocess.run(
            [
                ffprobe, "-v", "error", "-show_entries", "stream=codec_type",
                "-of", "csv=p=0", out_path,
            ],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        kinds = set(line.strip() for line in probe.stdout.splitlines() if line.strip())
        self.assertIn("video", kinds)
        self.assertIn("audio", kinds)


if __name__ == "__main__":
    unittest.main()
