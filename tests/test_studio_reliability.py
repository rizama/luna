import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from luna import studio_service


class TestStudioReliability(unittest.TestCase):
    def test_export_studio_clip_to_workspace_cleans_placeholder_on_unexpected_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            src = ws / "clip.mp4"
            src.write_bytes(b"source-mp4")
            rendered = ws / "rendered.mp4"
            rendered.write_bytes(b"rendered-mp4")
            proj = {"project_id": "proj_1", "platform": "youtube", "action": "type_yt_ai_clip"}
            clip_rec = {"id": "c1", "title": "Clip 1", "filename": "clip.mp4"}

            with patch.object(
                studio_service,
                "_resolve_project_clip",
                return_value=(proj, str(ws), clip_rec, str(src), None),
            ), patch.object(
                studio_service,
                "export_studio_clip",
                return_value=(str(rendered), "rendered.mp4", None),
            ), patch.object(
                studio_service.shutil,
                "copy2",
                side_effect=OSError("disk full"),
            ):
                with self.assertRaises(OSError):
                    studio_service.export_studio_clip_to_workspace("proj_1", "c1", {})

            # Reserved 0-byte placeholder must be removed on unexpected failure
            self.assertFalse((ws / "clip_edited.mp4").exists())

    def test_filmstrip_manifest_temp_file_cleaned_on_replace_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            src = ws / "clip.mp4"
            src.write_bytes(b"source-mp4")

            def fake_ffmpeg(cmd, **kwargs):
                Path(cmd[-1]).write_bytes(b"J" * 512)
                return MagicMock(returncode=0, stdout="", stderr="")

            real_replace = os.replace
            calls = {"n": 0}

            def fail_second_replace(a, b):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OSError("manifest replace failed")
                return real_replace(a, b)

            with patch.object(studio_service.ffmpeg_setup, "ensure_ffmpeg", return_value=True), \
                    patch.object(
                        studio_service,
                        "_resolve_project_clip",
                        return_value=({}, str(ws), {}, str(src), None),
                    ), \
                    patch.object(studio_service, "_probe_video_info", return_value=(10.0, 1280, 720)), \
                    patch.object(studio_service.subprocess, "run", side_effect=fake_ffmpeg), \
                    patch.object(studio_service.os, "replace", side_effect=fail_second_replace):
                manifest, err = studio_service.get_or_build_studio_filmstrip("proj_1", "c1")

            self.assertIsNone(err)
            self.assertIsNotNone(manifest)
            cache_dir = ws / studio_service.STUDIO_CACHE_DIR
            leftover_tmps = [p.name for p in cache_dir.iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftover_tmps, [])


if __name__ == "__main__":
    unittest.main()
