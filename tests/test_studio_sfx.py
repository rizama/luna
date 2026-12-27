import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from luna import app as luna_app
from luna.clipper import branding_assets

VALID_MP3 = b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"\x00" * 64


class TestStudioSfxBridge(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.output_dir = os.path.join(self._tmp.name, "output")
        self.custom_dir = os.path.join(self._tmp.name, "custom_sfx")
        os.makedirs(self.output_dir, exist_ok=True)
        os.makedirs(self.custom_dir, exist_ok=True)

        self._orig_env = os.environ.get("SFX_ASSETS_DIR")
        os.environ.pop("SFX_ASSETS_DIR", None)

        self._p_out = patch.object(luna_app, "OUTPUT_DIR", self.output_dir)
        self._p_env = patch.object(luna_app, "_update_env_file", side_effect=self._apply_env)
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

    def _apply_env(self, updates):
        for k, v in updates.items():
            os.environ[k] = str(v)

    def _fake_save(self, project_id, clip_id, display_name, tmp_path, size):
        self.assertTrue(os.path.isfile(tmp_path))
        self.assertEqual(size, len(VALID_MP3))
        return {
            "url": f"/api/studio/{project_id}/music/{clip_id}.mp3",
            "filename": display_name,
            "size_bytes": size,
        }, None

    def test_from_sfx_happy_path_default_and_custom_preserves_source(self):
        # Default folder
        with patch.object(branding_assets, "_probe_audio_duration", return_value=1.0):
            r_up_def = self.client.post("/api/analyze/assets/sfx?filename=boom.mp3", content=VALID_MP3)
        self.assertEqual(r_up_def.status_code, 200)
        rec_def = r_up_def.json()
        def_path = os.path.join(rec_def["saved_dir"], rec_def["stored_filename"])

        with patch.object(luna_app.studio_service, "save_studio_music_from_file", side_effect=self._fake_save) as m_save:
            r_def = self.client.post(
                "/api/studio/proj1/music/from-sfx",
                json={"clip_id": "clip_a", "asset_id": rec_def["asset_id"]},
            )
        self.assertEqual(r_def.status_code, 200)
        self.assertEqual(r_def.json()["filename"], "boom.mp3")
        self.assertEqual(r_def.json()["size_bytes"], len(VALID_MP3))
        self.assertTrue(os.path.isfile(def_path))
        self.assertNotEqual(m_save.call_args.args[3], def_path)

        # Custom folder
        self.client.put("/api/analyze/assets/sfx/storage", json={"path": self.custom_dir})
        with patch.object(branding_assets, "_probe_audio_duration", return_value=1.0):
            r_up_cust = self.client.post("/api/analyze/assets/sfx?filename=vine-boom.mp3", content=VALID_MP3)
        self.assertEqual(r_up_cust.status_code, 200)
        rec_cust = r_up_cust.json()
        cust_path = os.path.join(self.custom_dir, rec_cust["stored_filename"])

        with patch.object(luna_app.studio_service, "save_studio_music_from_file", side_effect=self._fake_save) as m_save2:
            r_cust = self.client.post(
                "/api/studio/proj1/music/from-sfx",
                json={"asset_id": rec_cust["asset_id"]},
            )
        self.assertEqual(r_cust.status_code, 200)
        self.assertEqual(m_save2.call_args.args[1], "clip")  # default clip_id
        self.assertEqual(r_cust.json()["filename"], "vine-boom.mp3")
        self.assertTrue(os.path.isfile(cust_path))
        self.assertNotEqual(m_save2.call_args.args[3], cust_path)

        # Verify response shape matches /api/studio/{project_id}/music
        with patch.object(luna_app.studio_service, "save_studio_music_from_file", side_effect=self._fake_save):
            r_upload = self.client.post(
                "/api/studio/proj1/music?clip_id=clip_a&filename=boom.mp3",
                content=VALID_MP3,
            )
        self.assertEqual(r_upload.status_code, 200)
        self.assertEqual(set(r_def.json().keys()), set(r_upload.json().keys()))

    def test_from_sfx_error_mapping(self):
        # Invalid JSON
        r_bad_json = self.client.post(
            "/api/studio/proj1/music/from-sfx",
            content=b"{not-json",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(r_bad_json.status_code, 400)

        # Non-object JSON
        r_list = self.client.post("/api/studio/proj1/music/from-sfx", json=["sfx_1234567890ab"])
        self.assertEqual(r_list.status_code, 400)

        # Missing/empty asset_id
        r_empty = self.client.post("/api/studio/proj1/music/from-sfx", json={"clip_id": "c1", "asset_id": ""})
        self.assertEqual(r_empty.status_code, 400)

        # Invalid asset_id format -> 400
        r_bad_id = self.client.post("/api/studio/proj1/music/from-sfx", json={"asset_id": "../bad"})
        self.assertEqual(r_bad_id.status_code, 400)

        # Valid format but not found -> 404
        r_missing = self.client.post("/api/studio/proj1/music/from-sfx", json={"asset_id": "sfx_000000000000"})
        self.assertEqual(r_missing.status_code, 404)

        # Missing project -> 404
        with patch.object(branding_assets, "_probe_audio_duration", return_value=1.0):
            r_up = self.client.post("/api/analyze/assets/sfx?filename=hit.mp3", content=VALID_MP3)
        aid = r_up.json()["asset_id"]
        with patch.object(luna_app.studio_service, "save_studio_music_from_file", return_value=(None, "Project not found")):
            r_no_proj = self.client.post("/api/studio/missing/music/from-sfx", json={"asset_id": aid})
        self.assertEqual(r_no_proj.status_code, 404)

        # Exceeds limit -> 413
        with patch.object(luna_app.studio_service, "save_studio_music_from_file", return_value=(None, "Audio file exceeds 60 MB limit")):
            r_big = self.client.post("/api/studio/proj1/music/from-sfx", json={"asset_id": aid})
        self.assertEqual(r_big.status_code, 413)


if __name__ == "__main__":
    unittest.main()
