import os
import unittest
from unittest.mock import patch

from luna.clipper import analyze_service
from luna.clipper.analyze_service import AnalysisValidationError, normalize_framing_options
from tests.test_analyze_p0 import AnalyzeTestBase
from tests.test_analyze_p2 import TestBrandingRenderAPI


class TestNormalizeFramingOptions(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(normalize_framing_options("9:16"), (False, "auto"))
        self.assertEqual(normalize_framing_options("9:16", True, None), (True, "auto"))
        self.assertEqual(normalize_framing_options("9:16", False, "  "), (False, "auto"))
        self.assertEqual(normalize_framing_options("1:1", True, "AUTO"), (True, "auto"))

    def test_invalid(self):
        with self.assertRaises(AnalysisValidationError):
            normalize_framing_options("9:16", False, "zoom")
        for bad in ("true", 1, None):
            with self.assertRaises(AnalysisValidationError):
                normalize_framing_options("9:16", bad, "auto")

    def test_wide_ratios_force_center(self):
        for ratio in ("16:9", "original"):
            for mode in ("auto", "dual_face", "gaming"):
                self.assertEqual(normalize_framing_options(ratio, True, mode), (False, "auto"))

    def test_square_and_portrait34_fall_back_to_face_track(self):
        for ratio in ("3:4", "1:1"):
            for mode in ("dual_face", "gaming"):
                self.assertEqual(normalize_framing_options(ratio, False, mode), (True, "auto"))

    def test_vertical_keeps_mode(self):
        self.assertEqual(normalize_framing_options("9:16", False, "gaming"), (True, "gaming"))
        self.assertEqual(normalize_framing_options("9:16", False, "Dual_Face"), (True, "dual_face"))


class TestRenderFramingAPI(AnalyzeTestBase):
    _setup_analysis = TestBrandingRenderAPI._setup_analysis
    _fake_crop_factory = TestBrandingRenderAPI._fake_crop_factory

    def _render(self, body):
        aid, _uid, path = self._setup_analysis()
        captured = {}

        def fake_save(**kwargs):
            captured["vault"] = kwargs
            item = kwargs["files_to_save"][0]
            return {
                "project_id": "p",
                "files": [{"filename": os.path.basename(item["file_path"]), "url": "/media-vault/x.mp4"}],
            }

        def fake_concat(clip_paths, out_path):
            with open(out_path, "wb") as fh:
                fh.write(b"merged")
            return out_path

        with (
            patch("luna.app._safe_local_upload_path", return_value=path),
            patch.object(analyze_service, "crop_highlights_local", side_effect=self._fake_crop_factory(captured)),
            patch.object(analyze_service, "_concat_rendered_clips", side_effect=fake_concat),
            patch.object(analyze_service, "_probe_stream_duration_s", return_value=0.0),
            patch("luna.app._save_project_to_vault", side_effect=fake_save),
        ):
            res = self.client.post(f"/api/analyze/{aid}/render-selected", json=body)
            if res.status_code != 200:
                return res, None, captured
            job = self.wait_render_job(res.json()["job_id"])
        return res, job, captured

    def test_invalid_mode_rejected_400(self):
        res, _job, _c = self._render({"clip_ids": ["clip_1"], "framing_mode": "zoom"})
        self.assertEqual(res.status_code, 400, res.text)

    def test_invalid_face_detect_rejected_422(self):
        res, _job, _c = self._render({"clip_ids": ["clip_1"], "use_face_detect": "maybe"})
        self.assertEqual(res.status_code, 422, res.text)

    def test_default_keeps_legacy(self):
        _res, job, c = self._render({"clip_ids": ["clip_1"]})
        self.assertEqual(job["status"], "completed", job)
        self.assertFalse(job["use_face_detect"])
        self.assertEqual(job["framing_mode"], "auto")
        self.assertFalse(c["crop_kwargs"]["use_face_detect"])
        self.assertEqual(c["crop_kwargs"]["framing_mode"], "auto")
        self.assertEqual(c["vault"]["framing_mode"], "auto")

    def test_individual_passes_effective_values(self):
        _res, job, c = self._render({"clip_ids": ["clip_1"], "framing_mode": "gaming"})
        self.assertEqual(job["status"], "completed", job)
        self.assertTrue(job["use_face_detect"])
        self.assertEqual(job["framing_mode"], "gaming")
        self.assertTrue(c["crop_kwargs"]["use_face_detect"])
        self.assertEqual(c["crop_kwargs"]["framing_mode"], "gaming")
        self.assertEqual(c["vault"]["framing_mode"], "gaming")

    def test_merged_passes_effective_values(self):
        _res, job, c = self._render({
            "clip_ids": ["clip_1", "clip_2"], "render_mode": "merged", "framing_mode": "dual_face",
        })
        self.assertEqual(job["status"], "completed", job)
        self.assertEqual(job["framing_mode"], "dual_face")
        self.assertTrue(c["crop_kwargs"]["use_face_detect"])
        self.assertEqual(c["crop_kwargs"]["framing_mode"], "dual_face")
        self.assertEqual(c["vault"]["framing_mode"], "dual_face")

    def test_square_downgrades_to_face_track(self):
        _res, job, c = self._render({"clip_ids": ["clip_1"], "aspect_ratio": "1:1", "framing_mode": "gaming"})
        self.assertEqual(job["status"], "completed", job)
        self.assertTrue(c["crop_kwargs"]["use_face_detect"])
        self.assertEqual(c["crop_kwargs"]["framing_mode"], "auto")

    def test_wide_forces_center(self):
        _res, job, c = self._render({
            "clip_ids": ["clip_1"], "aspect_ratio": "16:9", "use_face_detect": True, "framing_mode": "gaming",
        })
        self.assertEqual(job["status"], "completed", job)
        self.assertFalse(job["use_face_detect"])
        self.assertFalse(c["crop_kwargs"]["use_face_detect"])


if __name__ == "__main__":
    unittest.main()
