import os
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from luna.app import (
    MAX_LOCAL_VIDEO_BYTES,
    _safe_local_upload_path,
    _worker_process,
    app,
    cleanup_expired_jobs,
    job_cancel_events,
    job_finished,
    job_requests,
    jobs,
    ProcessRequest,
)


class TestUploadVideoApi(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._out_patch = patch("luna.app.OUTPUT_DIR", self._tmp.name)
        self._out_patch.start()
        self.client = TestClient(app)

    def tearDown(self):
        self._out_patch.stop()
        self._tmp.cleanup()

    def test_rejects_unsupported_extension(self):
        res = self.client.post("/api/upload-video?filename=notes.txt", content=b"hello")
        self.assertEqual(res.status_code, 400)
        self.assertIn("Unsupported video format", res.json()["detail"])

    def test_rejects_empty_file(self):
        res = self.client.post("/api/upload-video?filename=clip.mp4", content=b"")
        self.assertEqual(res.status_code, 400)
        self.assertIn("empty", res.json()["detail"].lower())

    def test_rejects_oversized_upload(self):
        with patch("luna.app.MAX_LOCAL_VIDEO_BYTES", 8):
            res = self.client.post("/api/upload-video?filename=big.mp4", content=b"0123456789")
        self.assertEqual(res.status_code, 413)
        self.assertIn("2 GB", res.json()["detail"])

    def test_upload_success_returns_metadata(self):
        with patch("luna.app._probe_local_video_meta", return_value={"duration": 125.5, "width": 1920, "height": 1080}):
            res = self.client.post("/api/upload-video?filename=My%20Demo.mp4", content=b"fake-mp4-bytes")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertRegex(body["upload_id"], r"^[0-9a-f]{12}$")
        self.assertTrue(body["filename"].endswith(".mp4"))
        self.assertEqual(body["duration"], 125.5)
        self.assertEqual(body["width"], 1920)
        self.assertEqual(body["height"], 1080)
        resolved = _safe_local_upload_path(body["upload_id"])
        self.assertTrue(os.path.isfile(resolved))

    def test_safe_local_upload_path_rejects_traversal(self):
        with self.assertRaises(ValueError):
            _safe_local_upload_path("../etc")
        with self.assertRaises(ValueError):
            _safe_local_upload_path("deadbeef0000")

    def test_max_local_video_bytes_is_2gb(self):
        self.assertEqual(MAX_LOCAL_VIDEO_BYTES, 2 * 1024 * 1024 * 1024)


class TestProcessLocalVideo(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._out_patch = patch("luna.app.OUTPUT_DIR", self._tmp.name)
        self._out_patch.start()
        self.upload_id = "abcdef123456"
        up_dir = os.path.join(self._tmp.name, "_uploads", self.upload_id)
        os.makedirs(up_dir, exist_ok=True)
        self.video_path = os.path.join(up_dir, "sample.mp4")
        with open(self.video_path, "wb") as f:
            f.write(b"fake-video")
        self.client = TestClient(app)

    def tearDown(self):
        jobs.clear()
        job_requests.clear()
        job_cancel_events.clear()
        job_finished.clear()
        self._out_patch.stop()
        self._tmp.cleanup()

    def test_process_rejects_unsupported_action_for_local_video(self):
        res = self.client.post(
            "/api/process",
            json={"url": "", "local_video_id": self.upload_id, "action": "type_yt_mp3"},
        )
        self.assertEqual(res.status_code, 400)

    def test_process_rejects_youtube_only_transcribe_for_local_ai_clip(self):
        with (
            patch("luna.app.free_fast_mode", return_value=False),
            patch("luna.app.transcribe_provider", return_value="youtube"),
        ):
            res = self.client.post(
                "/api/process",
                json={"url": "", "local_video_id": self.upload_id, "action": "type_yt_ai_clip"},
            )
        self.assertEqual(res.status_code, 400)
        self.assertIn("no YouTube captions", res.json()["detail"])

    def test_process_accepts_local_video_for_full_video_and_trimmer(self):
        with (
            patch("luna.app.validate_workspace_assignment", return_value=None),
            patch("luna.app._worker_process"),
        ):
            res_vid = self.client.post(
                "/api/process",
                json={"url": "", "local_video_id": self.upload_id, "action": "type_yt_video", "workspace_name": "Local WS"},
            )
            res_trim = self.client.post(
                "/api/process",
                json={
                    "url": "",
                    "local_video_id": self.upload_id,
                    "action": "type_yt_clip",
                    "workspace_name": "Local Trim",
                    "segments": [{"start_time": "00:00", "end_time": "00:10"}],
                },
            )
        self.assertEqual(res_vid.status_code, 200)
        self.assertEqual(res_trim.status_code, 200)

    def test_worker_routes_local_video_for_ai_clip_full_video_and_trim(self):
        req_ai = ProcessRequest(url="", local_video_id=self.upload_id, action="type_yt_ai_clip", workspace_name="AI WS")
        jobs["jobai001"] = {"id": "jobai001", "logs": [], "results": [], "progress": 0.0}
        with (
            patch("luna.app.generate_shorts", return_value={"shorts": [], "title": "sample"}) as mock_gs,
            patch("luna.app._save_project_to_vault", return_value=None),
        ):
            _worker_process("jobai001", req_ai)
        self.assertEqual(mock_gs.call_args.kwargs["youtube_url"], self.video_path)

        req_vid = ProcessRequest(url="", local_video_id=self.upload_id, action="type_yt_video", workspace_name="Vid WS")
        jobs["jobvid01"] = {"id": "jobvid01", "logs": [], "results": [], "progress": 0.0}
        with (
            patch("luna.app._evaluate_video_reencode", return_value=(False, 0, None)),
            patch("luna.app._save_project_to_vault", return_value=None) as mock_save,
        ):
            _worker_process("jobvid01", req_vid)
        self.assertEqual(mock_save.call_args.kwargs["platform"], "local")
        self.assertIsNone(mock_save.call_args.kwargs["source_url"])

        req_trim = ProcessRequest(
            url="",
            local_video_id=self.upload_id,
            action="type_yt_clip",
            workspace_name="Trim WS",
            segments=[{"start_time": "00:00", "end_time": "00:05"}],
        )
        jobs["jobtrm01"] = {"id": "jobtrm01", "logs": [], "results": [], "progress": 0.0}
        with (
            patch("luna.app.extract_clip_segment") as mock_trim,
            patch("luna.app._save_project_to_vault", return_value=None),
        ):
            _worker_process("jobtrm01", req_trim)
        self.assertEqual(mock_trim.call_args.args[0], self.video_path)


class TestUploadCleanup(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._out_patch = patch("luna.app.OUTPUT_DIR", self._tmp.name)
        self._out_patch.start()
        self.uploads_root = os.path.join(self._tmp.name, "_uploads")
        self.active_id = "aaaaaaaaaaaa"
        self.expired_id = "bbbbbbbbbbbb"
        for upload_id in (self.active_id, self.expired_id):
            folder = os.path.join(self.uploads_root, upload_id)
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, "v.mp4"), "wb") as f:
                f.write(b"x")
            old = time.time() - 48 * 3600
            os.utime(folder, (old, old))

    def tearDown(self):
        jobs.clear()
        job_requests.clear()
        self._out_patch.stop()
        self._tmp.cleanup()

    def test_cleanup_removes_expired_upload_but_keeps_active_job_upload(self):
        jobs["jobactive1"] = {"id": "jobactive1", "status": "processing"}
        job_requests["jobactive1"] = {"local_video_id": self.active_id}
        cleanup_expired_jobs(max_age_hours=24)
        self.assertTrue(os.path.isdir(os.path.join(self.uploads_root, self.active_id)))
        self.assertFalse(os.path.exists(os.path.join(self.uploads_root, self.expired_id)))

    def test_cleanup_removes_expired_upload_when_no_job_references_it(self):
        cleanup_expired_jobs(max_age_hours=24)
        self.assertFalse(os.path.exists(os.path.join(self.uploads_root, self.expired_id)))
        self.assertFalse(os.path.exists(os.path.join(self.uploads_root, self.active_id)))


if __name__ == "__main__":
    unittest.main()
