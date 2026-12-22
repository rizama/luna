import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from luna.analyze_routes import router as analyze_router  # noqa: F401
from luna.app import app
from luna.clipper import analyze_service


def _transcript(total=120.0, step=10.0):
    segments = []
    start = 0.0
    idx = 0
    while start < total:
        end = min(total, start + step)
        segments.append({
            "start": start,
            "end": end,
            "text": f"kalimat ke {idx} tentang topik penting dan cerita seru.",
        })
        start = end
        idx += 1
    return {"duration": total, "segments": segments}


def _highlights():
    return {
        "highlights": [
            {
                "start_time": 10.0,
                "end_time": 32.0,
                "peak_time": 18.0,
                "score": 84.6,
                "title": "Punchline Utama",
                "caption": "Momen lucu saat karakter utama kalah taruhan.",
            },
            {
                "start_time": 60.0,
                "end_time": 80.4,
                "peak_time": 66.0,
                "score": 141.2,
                "title": "Klimaks Cerita",
                "caption": "Ketegangan memuncak sebelum keputusan akhir.",
            },
        ]
    }


class AnalyzeTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.out_patch = patch("luna.app.OUTPUT_DIR", self._tmp.name)
        self.out_patch.start()
        self.addCleanup(self.out_patch.stop)
        self.client = TestClient(app)
        analyze_service._analyze_jobs.clear()
        analyze_service._analyze_cancel_events.clear()
        analyze_service._render_jobs.clear()

    def wait_job(self, job_id, timeout=5.0):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            res = self.client.get(f"/api/analyze/jobs/{job_id}")
            self.assertEqual(res.status_code, 200)
            last = res.json()
            if last["status"] in ("completed", "failed", "cancelled"):
                return last
            time.sleep(0.02)
        self.fail(f"job did not finish in time: {last}")

    def wait_render_job(self, job_id, timeout=5.0):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            res = self.client.get(f"/api/analyze/render-jobs/{job_id}")
            self.assertEqual(res.status_code, 200)
            last = res.json()
            if last["status"] in ("completed", "failed"):
                return last
            time.sleep(0.02)
        self.fail(f"render job did not finish in time: {last}")

    def run_url_analysis(self, highlights=None):
        with (
            patch("luna.app.external_url_problem", return_value=None),
            patch.object(analyze_service, "probe_youtube_metadata", return_value={
                "id": "abc123",
                "title": "Video Uji",
                "channel": "Kanal Uji",
                "duration": 120.0,
                "heatmap": [{"start": 0.0, "end": 30.0, "value": 0.4}, {"start": 30.0, "end": 60.0, "value": 1.2}],
                "chapters": [{"start": 0.0, "end": 60.0, "title": "Bab 1"}],
            }),
            patch.object(analyze_service, "fetch_native_transcript_only", return_value=_transcript()),
            patch.object(analyze_service, "download_audio_only") as mock_audio,
            patch.object(analyze_service, "get_highlights", return_value=highlights or _highlights()),
        ):
            res = self.client.post("/api/analyze/start", json={
                "url": "https://www.youtube.com/watch?v=abc123",
                "num_clips": 2,
                "clip_language": "id",
                "zero_api": False,
            })
            self.assertEqual(res.status_code, 200, res.text)
            job = self.wait_job(res.json()["job_id"])
        self.assertEqual(job["status"], "completed", job)
        mock_audio.assert_not_called()
        return job["analysis_id"]

    def create_local_analysis(self, video_bytes=b"fake-video-bytes", clips=None):
        upload_id = "abcdef123456"
        up_dir = os.path.join(self._tmp.name, "_uploads", upload_id)
        os.makedirs(up_dir, exist_ok=True)
        path = os.path.join(up_dir, "sample.mp4")
        with open(path, "wb") as fh:
            fh.write(video_bytes)
        with (
            patch("luna.app._safe_local_upload_path", return_value=path),
            patch.object(analyze_service, "transcribe_provider", return_value="auto"),
            patch.object(analyze_service, "transcribe_local", return_value=_transcript()),
            patch.object(analyze_service, "get_highlights", return_value=clips or _highlights()),
            patch.object(analyze_service, "_probe_duration_safe", return_value=120.0),
        ):
            res = self.client.post("/api/analyze/start", json={
                "local_video_id": upload_id,
                "num_clips": 2,
                "clip_language": "id",
                "zero_api": True,
            })
            self.assertEqual(res.status_code, 200, res.text)
            job = self.wait_job(res.json()["job_id"])
        self.assertEqual(job["status"], "completed", job)
        return job["analysis_id"], upload_id, path


class TestAnalyzePageAndStart(AnalyzeTestBase):
    def test_page_serves_template_or_friendly_fallback(self):
        res = self.client.get("/analyze")
        self.assertIn(res.status_code, (200, 404))
        self.assertIn("Analyze", res.text)

    def test_start_rejects_missing_source_and_bad_language(self):
        res = self.client.post("/api/analyze/start", json={"url": ""})
        self.assertEqual(res.status_code, 400)
        res = self.client.post("/api/analyze/start", json={
            "url": "https://www.youtube.com/watch?v=abc123",
            "clip_language": "fr",
        })
        # URL validation or language validation must reject before any job runs.
        self.assertIn(res.status_code, (400, 403))
        with patch("luna.app.external_url_problem", return_value=None):
            res = self.client.post("/api/analyze/start", json={
                "url": "https://www.youtube.com/watch?v=abc123",
                "clip_language": "fr",
            })
            self.assertEqual(res.status_code, 400)

    def test_start_rejects_local_when_transcriber_is_youtube_only(self):
        upload_id = "abcdef123456"
        up_dir = os.path.join(self._tmp.name, "_uploads", upload_id)
        os.makedirs(up_dir, exist_ok=True)
        path = os.path.join(up_dir, "sample.mp4")
        with open(path, "wb") as fh:
            fh.write(b"x")
        with (
            patch("luna.app._safe_local_upload_path", return_value=path),
            patch.object(analyze_service, "transcribe_provider", return_value="youtube"),
            patch.object(analyze_service, "free_fast_mode", return_value=False),
        ):
            res = self.client.post("/api/analyze/start", json={"local_video_id": upload_id})
        self.assertEqual(res.status_code, 400)
        self.assertIn("no youtube captions", res.json()["detail"].lower())

    def test_url_analysis_completes_without_download_or_render(self):
        with patch.object(analyze_service, "download_audio_only") as mock_audio:
            aid = self.run_url_analysis()
        mock_audio.assert_not_called()
        res = self.client.get(f"/api/analyze/{aid}")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["analysis_id"], aid)
        self.assertEqual(data["source_type"], "youtube")
        self.assertEqual(data["video_id"], "abc123")
        self.assertEqual(data["video_title"], "Video Uji")
        self.assertEqual(data["channel"], "Kanal Uji")
        self.assertEqual(data["duration"], 120.0)
        self.assertTrue(data["video_summary"])
        self.assertEqual(len(data["heatmap"]), 2)
        self.assertEqual(data["heatmap"][1]["value"], 1.0)
        self.assertEqual(data["heatmap"][1]["start"], 30.0)
        self.assertEqual(len(data["transcript"]), 12)
        self.assertEqual(data["transcript"][0]["index"], 0)
        self.assertEqual(len(data["clips"]), 2)
        clip = data["clips"][0]
        for key in (
            "clip_id", "title", "start", "end", "original_start", "original_end", "duration",
            "hook_time", "score", "reason", "transcript_text", "key_quotes", "marked",
        ):
            self.assertIn(key, clip)
        self.assertEqual(clip["clip_id"], "clip_1")
        self.assertEqual(clip["start"], 10.0)
        self.assertEqual(clip["end"], 32.0)
        self.assertEqual(clip["original_start"], 10.0)
        self.assertEqual(clip["original_end"], 32.0)
        self.assertEqual(clip["duration"], 22.0)
        self.assertEqual(clip["score"], 85)
        self.assertEqual(clip["hook_time"], 18.0)
        self.assertEqual(clip["marked"], False)
        self.assertIn("kalimat ke 1", clip["transcript_text"])
        segment_texts = [s["text"] for s in data["transcript"]]
        for quote in clip["key_quotes"]:
            self.assertIn(quote, segment_texts)
        self.assertEqual(data["clips"][1]["score"], 100)
        self.assertTrue(os.path.isfile(os.path.join(self._tmp.name, "_analyses", f"{aid}.json")))

    def test_local_analysis_uses_upload_and_sets_local_source_url(self):
        aid, upload_id, path = self.create_local_analysis()
        data = self.client.get(f"/api/analyze/{aid}").json()
        self.assertEqual(data["source_type"], "local")
        self.assertEqual(data["local_video_id"], upload_id)
        self.assertEqual(data["local_video_url"], f"/api/analyze/{aid}/source")
        self.assertIsNone(data["source_url"])
        self.assertIsNone(data["video_id"])
        self.assertEqual(data["video_title"], "sample")

    def test_cancel_running_job(self):
        started = threading.Event()
        release = threading.Event()

        def slow_probe(_url):
            started.set()
            release.wait(2.0)
            return {"id": "abc123", "title": "Slow", "duration": 60.0, "heatmap": []}

        with (
            patch("luna.app.external_url_problem", return_value=None),
            patch.object(analyze_service, "probe_youtube_metadata", side_effect=slow_probe),
        ):
            res = self.client.post("/api/analyze/start", json={"url": "https://www.youtube.com/watch?v=abc123"})
            self.assertEqual(res.status_code, 200)
            job_id = res.json()["job_id"]
            self.assertTrue(started.wait(1.0))
            cancel = self.client.post(f"/api/analyze/jobs/{job_id}/cancel")
            self.assertEqual(cancel.status_code, 200)
            self.assertEqual(cancel.json(), {"ok": True, "job_id": job_id})
            release.set()
            job = self.wait_job(job_id)
        self.assertEqual(job["status"], "cancelled")

    def test_unknown_job_cancel_returns_404(self):
        res = self.client.post("/api/analyze/jobs/nope/cancel")
        self.assertEqual(res.status_code, 404)


class TestAnalyzeHistoryAndPersistence(AnalyzeTestBase):
    def test_history_search_matches_title_transcript_and_quotes(self):
        aid = self.run_url_analysis()
        res = self.client.get("/api/analyze/history")
        self.assertEqual(res.status_code, 200)
        items = res.json()["items"]
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["analysis_id"], aid)
        self.assertEqual(item["video_title"], "Video Uji")
        self.assertEqual(item["source_type"], "youtube")
        self.assertEqual(item["video_id"], "abc123")
        self.assertEqual(item["clip_count"], 2)
        self.assertEqual(item["marked_count"], 0)
        self.assertEqual(item["matched_snippets"], [])

        res = self.client.get("/api/analyze/history", params={"q": "Punchline utama"})
        self.assertEqual(res.status_code, 200)
        hits = res.json()["items"]
        self.assertEqual(len(hits), 1)
        self.assertTrue(hits[0]["matched_snippets"])
        self.assertTrue(any("Punchline Utama" in s for s in hits[0]["matched_snippets"]))

        res = self.client.get("/api/analyze/history", params={"q": "kalimat ke 5"})
        self.assertEqual(len(res.json()["items"]), 1)
        res = self.client.get("/api/analyze/history", params={"q": "tidak-ada-di-sini"})
        self.assertEqual(res.json()["items"], [])

    def test_history_counts_marked_and_delete_removes_everything(self):
        aid = self.run_url_analysis()
        patch_res = self.client.patch(f"/api/analyze/{aid}/clips/clip_1", json={"marked": True})
        self.assertEqual(patch_res.status_code, 200)
        items = self.client.get("/api/analyze/history").json()["items"]
        self.assertEqual(items[0]["marked_count"], 1)

        raw_dir = os.path.join(self._tmp.name, "_analyses", aid, "raw")
        os.makedirs(raw_dir, exist_ok=True)
        with open(os.path.join(raw_dir, "clip.mp4"), "wb") as fh:
            fh.write(b"x")
        res = self.client.delete(f"/api/analyze/{aid}")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"ok": True})
        self.assertFalse(os.path.exists(os.path.join(self._tmp.name, "_analyses", f"{aid}.json")))
        self.assertFalse(os.path.exists(os.path.join(self._tmp.name, "_analyses", aid)))
        self.assertEqual(self.client.get(f"/api/analyze/{aid}").status_code, 404)
        self.assertEqual(self.client.delete(f"/api/analyze/{aid}").status_code, 404)

    def test_invalid_analysis_ids_are_rejected(self):
        for bad in ("abc", "zzzzzzzz", "1234567", "a" * 33):
            res = self.client.get(f"/api/analyze/{bad}")
            self.assertEqual(res.status_code, 400, bad)
        self.assertEqual(self.client.get("/api/analyze/12345678").status_code, 404)
        self.assertEqual(self.client.get("/api/analyze/not-hex/export").status_code, 400)


class TestClipCuration(AnalyzeTestBase):
    def test_patch_recalculates_duration_and_transcript_and_persists(self):
        aid = self.run_url_analysis()
        res = self.client.patch(f"/api/analyze/{aid}/clips/clip_1", json={
            "start": 5.0,
            "end": 25.0,
            "marked": True,
            "title": "Judul Baru",
        })
        self.assertEqual(res.status_code, 200, res.text)
        clip = res.json()
        self.assertEqual(clip["start"], 5.0)
        self.assertEqual(clip["end"], 25.0)
        self.assertEqual(clip["duration"], 20.0)
        self.assertEqual(clip["marked"], True)
        self.assertEqual(clip["title"], "Judul Baru")
        self.assertEqual(clip["original_start"], 10.0)
        self.assertEqual(clip["original_end"], 32.0)
        self.assertIn("kalimat ke 0", clip["transcript_text"])
        self.assertIn("kalimat ke 2", clip["transcript_text"])
        stored = self.client.get(f"/api/analyze/{aid}").json()["clips"][0]
        self.assertEqual(stored["title"], "Judul Baru")
        self.assertTrue(stored["marked"])

    def test_patch_validation_limits(self):
        aid = self.run_url_analysis()
        cases = [
            {"start": -1.0},
            {"start": 10.0 - 120.1},
            {"end": 32.0 + 120.1},
            {"start": 31.5, "end": 32.0},
            {"end": 120.5},
            {"start": 30.0, "end": 29.0},
        ]
        for body in cases:
            res = self.client.patch(f"/api/analyze/{aid}/clips/clip_1", json=body)
            self.assertEqual(res.status_code, 400, (body, res.text))
        # Exactly 120 seconds away is accepted when bounds remain valid.
        res = self.client.patch(f"/api/analyze/{aid}/clips/clip_1", json={"start": 0.0, "end": 120.0})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(self.client.patch(f"/api/analyze/{aid}/clips/missing", json={"marked": True}).status_code, 404)
        self.assertEqual(self.client.patch("/api/analyze/12345678/clips/clip_1", json={"marked": True}).status_code, 404)


class TestExports(AnalyzeTestBase):
    def test_timestamp_styles_and_scope(self):
        aid = self.run_url_analysis()
        self.client.patch(f"/api/analyze/{aid}/clips/clip_2", json={"marked": True})

        res = self.client.get(f"/api/analyze/{aid}/export", params={"format": "timestamps", "scope": "all", "ts_style": "only"})
        self.assertEqual(res.status_code, 200)
        lines = res.text.strip().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("00:10 - 00:32", lines[0])
        self.assertNotIn("Punchline", lines[0])

        res = self.client.get(f"/api/analyze/{aid}/export", params={"format": "timestamps", "scope": "all", "ts_style": "with_title"})
        self.assertIn("Punchline Utama", res.text)

        res = self.client.get(f"/api/analyze/{aid}/export", params={"format": "timestamps", "scope": "all", "ts_style": "youtube_chapters"})
        self.assertIn("00:10 Punchline Utama", res.text)

        res = self.client.get(f"/api/analyze/{aid}/export", params={"format": "timestamps", "scope": "marked", "ts_style": "only"})
        lines = res.text.strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("01:00 - 01:20", lines[0])

    def test_markdown_json_and_srt(self):
        aid = self.run_url_analysis()
        self.client.patch(f"/api/analyze/{aid}/clips/clip_1", json={"marked": True})

        md = self.client.get(f"/api/analyze/{aid}/export", params={"format": "markdown", "scope": "all"})
        self.assertEqual(md.status_code, 200)
        self.assertIn("# Video Uji", md.text)
        self.assertIn("Punchline Utama", md.text)
        self.assertIn("tentang topik penting", md.text)
        md_marked = self.client.get(f"/api/analyze/{aid}/export", params={"format": "markdown", "scope": "marked"})
        self.assertIn("Punchline Utama", md_marked.text)
        self.assertNotIn("Klimaks Cerita", md_marked.text)

        js = self.client.get(f"/api/analyze/{aid}/export", params={"format": "json", "scope": "all"})
        self.assertEqual(js.status_code, 200)
        payload = json.loads(js.text)
        self.assertEqual(payload["analysis_id"], aid)
        self.assertEqual(len(payload["clips"]), 2)

        srt = self.client.get(f"/api/analyze/{aid}/export", params={"format": "srt", "scope": "all"})
        self.assertEqual(srt.status_code, 200)
        self.assertRegex(srt.text, r"1\n00:00:10,000 --> 00:00:32,000\n")
        self.assertIn("2\n00:01:00,000 --> 00:01:20,400", srt.text)
        self.assertEqual(srt.text.count("-->"), 2)

    def test_invalid_export_params(self):
        aid = self.run_url_analysis()
        self.assertEqual(self.client.get(f"/api/analyze/{aid}/export", params={"format": "pdf"}).status_code, 400)
        self.assertEqual(self.client.get(f"/api/analyze/{aid}/export", params={"scope": "none"}).status_code, 400)
        self.assertEqual(self.client.get(f"/api/analyze/{aid}/export", params={"ts_style": "weird"}).status_code, 400)


class TestLocalSourceAndRawDownload(AnalyzeTestBase):
    def test_local_source_stream_supports_ranges(self):
        payload = b"0123456789abcdef"
        aid, _upload_id, path = self.create_local_analysis(video_bytes=payload)
        with patch("luna.app._safe_local_upload_path", return_value=path):
            res = self.client.get(f"/api/analyze/{aid}/source")
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.content, payload)
            self.assertEqual(res.headers.get("accept-ranges"), "bytes")

            res = self.client.get(f"/api/analyze/{aid}/source", headers={"Range": "bytes=4-7"})
            self.assertEqual(res.status_code, 206)
            self.assertEqual(res.content, b"4567")
            self.assertEqual(res.headers.get("content-range"), "bytes 4-7/16")
        # URL-based analysis has no local source stream.
        url_aid = self.run_url_analysis()
        self.assertEqual(self.client.get(f"/api/analyze/{url_aid}/source").status_code, 400)

    def test_download_raw_local_and_get_file(self):
        aid, _upload_id, path = self.create_local_analysis()

        def fake_cut(_src, out_path, start, end, cancel_event=None):
            with open(out_path, "wb") as fh:
                fh.write(f"raw-{start:.0f}-{end:.0f}".encode())

        with (
            patch("luna.app._safe_local_upload_path", return_value=path),
            patch.object(analyze_service, "_cut_clean_clip", side_effect=fake_cut) as mock_cut,
        ):
            res = self.client.post(f"/api/analyze/{aid}/download-raw", json={
                "clip_id": "clip_1",
                "start": 10.0,
                "end": 20.0,
            })
            self.assertEqual(res.status_code, 200, res.text)
            body = res.json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["clip_id"], "clip_1")
            self.assertTrue(body["filename"].endswith(".mp4"))
            self.assertEqual(body["download_url"], f"/api/analyze/{aid}/raw/{body['filename']}")
            mock_cut.assert_called_once()
            self.assertEqual(mock_cut.call_args.args[2], 10.0)
            self.assertEqual(mock_cut.call_args.args[3], 20.0)

            got = self.client.get(body["download_url"])
            self.assertEqual(got.status_code, 200)
            self.assertEqual(got.content, b"raw-10-20")
            raw_dir = os.path.join(self._tmp.name, "_analyses", aid, "raw")
            self.assertTrue(os.path.isfile(os.path.join(raw_dir, body["filename"])))

        self.assertEqual(self.client.post(f"/api/analyze/{aid}/download-raw", json={
            "clip_id": "missing", "start": 10.0, "end": 20.0,
        }).status_code, 404)
        self.assertEqual(self.client.post(f"/api/analyze/{aid}/download-raw", json={
            "clip_id": "clip_1", "start": 10.0, "end": 999.0,
        }).status_code, 400)

    def test_download_raw_url_uses_clip_sections(self):
        aid = self.run_url_analysis()
        section_dir = tempfile.mkdtemp(dir=self._tmp.name)
        section_path = os.path.join(section_dir, "section.mkv")
        with open(section_path, "wb") as fh:
            fh.write(b"fake-section")

        def fake_sections(_url, spans, **kwargs):
            self.assertEqual(spans, [(10.0, 20.0)])
            self.assertEqual(kwargs.get("padding"), 0.0)
            return [{"path": section_path, "start": 10.0, "cover_start": 10.0, "end": 20.0}]

        def fake_cut(src, out_path, start, end, cancel_event=None):
            with open(out_path, "wb") as fh:
                fh.write(b"raw-url")

        with (
            patch.object(analyze_service, "download_clip_sections", side_effect=fake_sections),
            patch.object(analyze_service, "_cut_clean_clip", side_effect=fake_cut) as mock_cut,
        ):
            res = self.client.post(f"/api/analyze/{aid}/download-raw", json={
                "clip_id": "clip_1", "start": 10.0, "end": 20.0,
            })
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(mock_cut.call_args.args[0], section_path)
        self.assertEqual(mock_cut.call_args.args[2], 0.0)
        self.assertEqual(mock_cut.call_args.args[3], 10.0)

    def test_raw_file_path_traversal_and_invalid_names(self):
        aid = self.run_url_analysis()
        for bad in ("evil.txt", "evil..mp4", "nested.mp4"):
            res = self.client.get(f"/api/analyze/{aid}/raw/{bad}")
            self.assertIn(res.status_code, (400, 404), bad)
        res = self.client.get(f"/api/analyze/{aid}/raw/..%2F..%2Fetc%2Fpasswd")
        self.assertIn(res.status_code, (400, 404))
        res = self.client.get("/api/analyze/12345678/raw/ok.mp4")
        self.assertEqual(res.status_code, 404)


class TestRenderSelected(AnalyzeTestBase):
    def test_render_selected_local_only_selected_clips_and_saves_to_vault(self):
        aid, _upload_id, path = self.create_local_analysis()
        self.client.patch(f"/api/analyze/{aid}/clips/clip_1", json={
            "start": 12.0, "end": 28.0, "title": "Versi Kurasi",
        })
        seen = {}

        def fake_crop(source_path, highlights, **kwargs):
            seen["source"] = source_path
            seen["highlights"] = highlights
            seen["aspect_ratio"] = kwargs.get("aspect_ratio")
            out = []
            for idx, hl in enumerate(highlights):
                out_path = os.path.join(kwargs["out_dir"], f"short_{idx:02d}.mp4")
                with open(out_path, "wb") as fh:
                    fh.write(b"rendered")
                out.append({
                    **hl,
                    "clip_url": out_path,
                    "start_time": hl["start_time"],
                    "end_time": hl["end_time"],
                })
            return out

        def fake_save(**kwargs):
            seen["vault_kwargs"] = kwargs
            files = []
            for idx, item in enumerate(kwargs["files_to_save"]):
                files.append({
                    "filename": os.path.basename(item["file_path"]),
                    "url": f"/media-vault/AI-Clips/Picks/short_{idx:02d}.mp4",
                })
            return {"project_id": "proj_test", "workspace_name": kwargs["workspace_name"], "files": files}

        with (
            patch("luna.app._safe_local_upload_path", return_value=path),
            patch.object(analyze_service, "crop_highlights_local", side_effect=fake_crop),
            patch("luna.app._save_project_to_vault", side_effect=fake_save),
        ):
            res = self.client.post(f"/api/analyze/{aid}/render-selected", json={
                "clip_ids": ["clip_1"],
                "aspect_ratio": "9:16",
                "workspace_name": "Analyze Picks",
            })
            self.assertEqual(res.status_code, 200, res.text)
            self.assertEqual(res.json()["status"], "queued")
            job = self.wait_render_job(res.json()["job_id"])

        self.assertEqual(job["status"], "completed", job)
        self.assertEqual(job["progress"], 100)
        self.assertEqual(job["workspace_id"], "proj_test")
        self.assertEqual(job["error"], None)
        self.assertEqual(len(job["results"]), 1)
        result = job["results"][0]
        self.assertEqual(result["clip_id"], "clip_1")
        self.assertEqual(result["title"], "Versi Kurasi")
        self.assertEqual(result["url"], "/media-vault/AI-Clips/Picks/short_00.mp4")
        self.assertEqual(seen["source"], path)
        self.assertEqual(len(seen["highlights"]), 1)
        self.assertEqual(seen["highlights"][0]["start_time"], 12.0)
        self.assertEqual(seen["highlights"][0]["end_time"], 28.0)
        self.assertEqual(seen["aspect_ratio"], "9:16")
        self.assertEqual(seen["vault_kwargs"]["workspace_name"], "Analyze Picks")
        self.assertEqual(seen["vault_kwargs"]["action"], "ai_clip")

    def test_render_selected_url_downloads_sections_for_selected_ranges(self):
        aid = self.run_url_analysis()
        section_dir = tempfile.mkdtemp(dir=self._tmp.name)
        section_path = os.path.join(section_dir, "section.mkv")
        with open(section_path, "wb") as fh:
            fh.write(b"fake-section")
        spans_seen = {}

        def fake_sections(_url, spans, **kwargs):
            spans_seen["spans"] = spans
            return [{"path": section_path, "start": 0.0, "cover_start": 0.0, "end": 120.0}]

        def fake_crop(source_path, highlights, **kwargs):
            spans_seen["source"] = source_path
            spans_seen["highlights"] = highlights
            out = []
            for idx, hl in enumerate(highlights):
                out_path = os.path.join(kwargs["out_dir"], f"short_{idx:02d}.mp4")
                with open(out_path, "wb") as fh:
                    fh.write(b"rendered")
                out.append({**hl, "clip_url": out_path, "start_time": hl["start_time"], "end_time": hl["end_time"]})
            return out

        with (
            patch.object(analyze_service, "download_clip_sections", side_effect=fake_sections),
            patch.object(analyze_service, "crop_highlights_local", side_effect=fake_crop),
            patch("luna.app._save_project_to_vault", return_value={"project_id": "proj_url", "files": []}),
        ):
            res = self.client.post(f"/api/analyze/{aid}/render-selected", json={
                "clip_ids": ["clip_2"],
                "aspect_ratio": "1:1",
                "workspace_name": "Picks URL",
            })
            self.assertEqual(res.status_code, 200, res.text)
            job = self.wait_render_job(res.json()["job_id"])
        self.assertEqual(job["status"], "completed", job)
        self.assertEqual(spans_seen["spans"], [(60.0, 80.4)])
        self.assertEqual(spans_seen["source"], section_path)
        self.assertEqual(len(spans_seen["highlights"]), 1)
        self.assertEqual(spans_seen["highlights"][0]["_section_path"], section_path)
        self.assertEqual(spans_seen["highlights"][0]["_section_offset"], 0.0)
        self.assertEqual(job["workspace_id"], "proj_url")

    def test_render_selected_validation(self):
        aid = self.run_url_analysis()
        self.assertEqual(self.client.post(f"/api/analyze/{aid}/render-selected", json={
            "clip_ids": [],
        }).status_code, 400)
        self.assertEqual(self.client.post(f"/api/analyze/{aid}/render-selected", json={
            "clip_ids": ["nope"],
        }).status_code, 404)
        self.assertEqual(self.client.post(f"/api/analyze/{aid}/render-selected", json={
            "clip_ids": ["clip_1"], "aspect_ratio": "4:3",
        }).status_code, 400)
        self.assertEqual(self.client.get("/api/analyze/render-jobs/missing").status_code, 404)


if __name__ == "__main__":
    unittest.main()
