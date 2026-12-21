import json
import os
import tempfile
import unittest
from unittest.mock import patch

from luna.clipper import analyze_service
from luna.clipper.caption_parser import (
    CaptionParseError,
    parse_srt,
    parse_transcript,
    parse_txt,
)

from tests.test_analyze_p0 import AnalyzeTestBase, _highlights, _transcript


def _three_highlights():
    return {
        "highlights": [
            {
                "start_time": 10.0,
                "end_time": 30.0,
                "peak_time": 18.0,
                "score": 84.6,
                "title": "Punchline Utama",
                "caption": "Momen lucu pertama.",
            },
            {
                "start_time": 40.0,
                "end_time": 60.0,
                "peak_time": 46.0,
                "score": 70.0,
                "title": "Bagian Kedua",
                "caption": "Penjelasan lanjutan.",
            },
            {
                "start_time": 70.0,
                "end_time": 90.0,
                "peak_time": 78.0,
                "score": 91.2,
                "title": "Klimaks Cerita",
                "caption": "Ketegangan memuncak.",
            },
        ]
    }


class TestCaptionParser(unittest.TestCase):
    def test_srt_bom_tags_multiline_and_timestamp_variants(self):
        content = (
            "\ufeff1\r\n"
            "00:00:01,500 --> 00:00:04,000\r\n"
            "<i>Halo</i> semua\r\n"
            "baris dua\r\n"
            "\r\n"
            "2\r\n"
            "00:00:05.250 --> 00:00:07.000\r\n"
            "{\\an8}Bersambung\r\n"
            "\r\n"
            "3\r\n"
            "00:12,000 --> 00:15,500\r\n"
            "Penutup\r\n"
        )
        segments = parse_srt(content)
        self.assertEqual(len(segments), 3)
        self.assertEqual(segments[0], {"start": 1.5, "end": 4.0, "text": "Halo semua baris dua"})
        self.assertEqual(segments[1], {"start": 5.25, "end": 7.0, "text": "Bersambung"})
        self.assertEqual(segments[2], {"start": 12.0, "end": 15.5, "text": "Penutup"})

    def test_srt_bad_order_gets_minimum_duration(self):
        segments = parse_srt("1\n00:00:05,000 --> 00:00:03,000\nTerbalik\n")
        self.assertEqual(segments, [{"start": 5.0, "end": 5.5, "text": "Terbalik"}])

    def test_txt_supported_timestamp_formats_and_inferred_ends(self):
        content = "\n".join([
            "[00:05 - 00:08] Halo",
            "[00:10] Satu",
            "00:15 - Dua",
            "[00:20] Tiga",
            "00:25 Empat",
            "[00:01:00 - 00:01:05] Lima",
            "[00:40] Ulang A",
            "[00:40] Ulang B",
            "[00:50 - 00:49] Terbalik",
        ])
        segments = parse_txt(content)
        by_text = {seg["text"]: seg for seg in segments}
        self.assertEqual(by_text["Halo"], {"start": 5.0, "end": 8.0, "text": "Halo"})
        self.assertEqual(by_text["Satu"], {"start": 10.0, "end": 15.0, "text": "Satu"})
        self.assertEqual(by_text["Dua"], {"start": 15.0, "end": 20.0, "text": "Dua"})
        self.assertEqual(by_text["Tiga"], {"start": 20.0, "end": 25.0, "text": "Tiga"})
        self.assertEqual(by_text["Empat"], {"start": 25.0, "end": 40.0, "text": "Empat"})
        self.assertEqual(by_text["Lima"], {"start": 60.0, "end": 65.0, "text": "Lima"})
        self.assertEqual(by_text["Ulang A"], {"start": 40.0, "end": 40.5, "text": "Ulang A"})
        self.assertEqual(by_text["Ulang B"], {"start": 40.0, "end": 50.0, "text": "Ulang B"})
        self.assertEqual(by_text["Terbalik"], {"start": 50.0, "end": 50.5, "text": "Terbalik"})
        self.assertEqual([seg["start"] for seg in segments], sorted(seg["start"] for seg in segments))

    def test_parse_transcript_validates_format_encoding_and_size(self):
        parsed = parse_transcript(b"1\n00:00:02,000 --> 00:00:04,000\nHalo\n", "../evil.srt")
        self.assertEqual(parsed["filename"], "evil.srt")
        self.assertEqual(parsed["format"], "srt")
        self.assertEqual(parsed["segment_count"], 1)
        self.assertEqual(parsed["duration"], 4.0)

        with self.assertRaises(CaptionParseError):
            parse_transcript(b"1\n00:00:02,000 --> 00:00:04,000\nHalo\n", "notes.vtt")
        with self.assertRaises(CaptionParseError):
            parse_transcript(b"tanpa timestamp sama sekali", "plain.txt")
        with self.assertRaises(CaptionParseError):
            parse_transcript(b"00:00 Halo\x00", "binary.srt")
        with self.assertRaises(CaptionParseError):
            parse_transcript(b"", "empty.txt")
        with self.assertRaises(CaptionParseError):
            parse_transcript(b"a" * (5 * 1024 * 1024 + 1), "big.txt")

        many_lines = "\n".join(f"00:00 Kalimat {idx}" for idx in range(50001)).encode("utf-8")
        with self.assertRaises(CaptionParseError):
            parse_transcript(many_lines, "too-many.txt")

    def test_parse_transcript_accepts_valid_txt(self):
        parsed = parse_transcript("[00:12] Halo dunia".encode("utf-8"), "catatan.txt")
        self.assertEqual(parsed["format"], "txt")
        self.assertEqual(parsed["segments"], [{"start": 12.0, "end": 16.0, "text": "Halo dunia"}])


class TestTranscriptUploadAPI(AnalyzeTestBase):
    def test_upload_preview_persist_and_delete(self):
        srt = (
            "1\n00:00:01,000 --> 00:00:03,000\nSatu\n\n"
            "2\n00:00:04,000 --> 00:00:06,000\nDua\n\n"
            "3\n00:00:07,000 --> 00:00:09,000\nTiga\n\n"
            "4\n00:00:10,000 --> 00:00:12,000\nEmpat\n"
        ).encode("utf-8")
        res = self.client.post(
            "/api/analyze/upload-transcript",
            params={"filename": "podcast.srt"},
            content=srt,
        )
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertEqual(body["filename"], "podcast.srt")
        self.assertEqual(body["format"], "srt")
        self.assertEqual(body["segment_count"], 4)
        self.assertEqual(body["duration"], 12.0)
        self.assertEqual(len(body["preview"]), 3)
        self.assertEqual(body["preview"][0], {"start": 1.0, "end": 3.0, "text": "Satu"})
        staged_path = os.path.join(
            self._tmp.name, "_analyses", "_transcripts", f"{body['transcript_id']}.json"
        )
        self.assertTrue(os.path.isfile(staged_path))
        with open(staged_path, "r", encoding="utf-8") as fh:
            stored = json.load(fh)
        self.assertEqual(len(stored["segments"]), 4)

        delete = self.client.delete(f"/api/analyze/transcripts/{body['transcript_id']}")
        self.assertEqual(delete.status_code, 200)
        self.assertEqual(delete.json(), {"ok": True})
        self.assertFalse(os.path.exists(staged_path))
        self.assertEqual(
            self.client.delete(f"/api/analyze/transcripts/{body['transcript_id']}").status_code,
            404,
        )
        self.assertEqual(self.client.delete("/api/analyze/transcripts/zz").status_code, 400)

    def test_upload_rejects_bad_inputs_without_leaving_files(self):
        cases = [
            ("notes.vtt", b"00:00:01.000 --> 00:00:02.000\nHalo\n"),
            ("plain.txt", b"halo tanpa timestamp"),
            ("binary.txt", b"00:01 halo\x00dunia"),
            ("empty.srt", b""),
            ("big.txt", b"a" * (5 * 1024 * 1024 + 1)),
        ]
        for filename, payload in cases:
            res = self.client.post(
                "/api/analyze/upload-transcript",
                params={"filename": filename},
                content=payload,
            )
            self.assertEqual(res.status_code, 400, (filename, res.text))
        transcripts_dir = os.path.join(self._tmp.name, "_analyses", "_transcripts")
        if os.path.isdir(transcripts_dir):
            self.assertEqual(os.listdir(transcripts_dir), [])

    def test_upload_path_traversal_filename_is_basename(self):
        res = self.client.post(
            "/api/analyze/upload-transcript",
            params={"filename": "../../secret.txt"},
            content=b"[00:05] Halo",
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["filename"], "secret.txt")
        self.assertEqual(res.json()["format"], "txt")


class TestAnalysisRange(AnalyzeTestBase):
    def _run_range_analysis(
        self,
        *,
        duration=180.0,
        range_start=None,
        range_end=None,
        highlights=None,
        transcript=None,
        metadata_extra=None,
    ):
        captured = {}
        meta = {
            "id": "abc123",
            "title": "Video Panjang",
            "channel": "Kanal Uji",
            "duration": duration,
            "heatmap": [
                {"start": 0.0, "end": 30.0, "value": 0.4},
                {"start": 30.0, "end": 60.0, "value": 0.2},
                {"start": 60.0, "end": 120.0, "value": 1.0},
                {"start": 120.0, "end": 180.0, "value": 0.5},
            ],
            "chapters": [],
        }
        if metadata_extra:
            meta.update(metadata_extra)

        def fake_highlights(transcript_arg, **kwargs):
            captured["transcript"] = transcript_arg
            captured["heatmap"] = kwargs.get("heatmap")
            captured["num_clips"] = kwargs.get("num_clips")
            return highlights if highlights is not None else _highlights()

        with (
            patch("luna.app.external_url_problem", return_value=None),
            patch.object(analyze_service, "probe_youtube_metadata", return_value=meta),
            patch.object(
                analyze_service,
                "fetch_native_transcript_only",
                return_value=transcript if transcript is not None else _transcript(duration),
            ),
            patch.object(analyze_service, "download_audio_only") as mock_audio,
            patch.object(analyze_service, "transcribe_local") as mock_transcribe,
            patch.object(analyze_service, "get_highlights", side_effect=fake_highlights),
        ):
            res = self.client.post("/api/analyze/start", json={
                "url": "https://www.youtube.com/watch?v=abc123",
                "num_clips": 4,
                "clip_language": "id",
                "zero_api": False,
                "range_start": range_start,
                "range_end": range_end,
            })
            self.assertEqual(res.status_code, 200, res.text)
            job = self.wait_job(res.json()["job_id"])
        mock_audio.assert_not_called()
        mock_transcribe.assert_not_called()
        return job, captured

    def test_range_filters_segments_heatmap_clamps_clips_and_keeps_full_transcript(self):
        highlights = {
            "highlights": [
                {"start_time": 50.0, "end_time": 70.0, "peak_time": 55.0, "score": 80, "title": "A"},
                {"start_time": 70.0, "end_time": 110.0, "peak_time": 90.0, "score": 90, "title": "B"},
                {"start_time": 100.0, "end_time": 130.0, "peak_time": 115.0, "score": 70, "title": "C"},
                {"start_time": 119.5, "end_time": 125.0, "peak_time": 119.8, "score": 60, "title": "Short"},
            ]
        }
        job, captured = self._run_range_analysis(
            range_start="01:00",
            range_end="02:00",
            highlights=highlights,
        )
        self.assertEqual(job["status"], "completed", job)
        data = self.client.get(f"/api/analyze/{job['analysis_id']}").json()
        self.assertEqual(data["analysis_range"], {"start": 60.0, "end": 120.0})
        self.assertEqual(data["transcript_source"], "youtube")
        self.assertEqual(len(data["transcript"]), 18)
        self.assertEqual(data["transcript"][0]["start"], 0.0)
        self.assertEqual(data["transcript"][-1]["end"], 180.0)

        scoped = captured["transcript"]["segments"]
        self.assertEqual(len(scoped), 6)
        self.assertTrue(all(seg["start"] >= 60.0 and seg["end"] <= 120.0 for seg in scoped))
        self.assertEqual(scoped[0]["start"], 60.0)
        self.assertEqual(captured["heatmap"], [{"start": 60.0, "end": 120.0, "value": 1.0}])
        self.assertEqual(len(data["heatmap"]), 4)

        self.assertEqual(len(data["clips"]), 3)
        self.assertEqual([c["title"] for c in data["clips"]], ["A", "B", "C"])
        self.assertEqual([c["clip_id"] for c in data["clips"]], ["clip_1", "clip_2", "clip_3"])
        for clip in data["clips"]:
            self.assertGreaterEqual(clip["start"], 60.0)
            self.assertLessEqual(clip["end"], 120.0)
            self.assertGreaterEqual(clip["end"] - clip["start"], 1.0)
        self.assertEqual(data["clips"][0]["start"], 60.0)
        self.assertEqual(data["clips"][0]["end"], 70.0)
        self.assertEqual(data["clips"][2]["end"], 120.0)

        history = self.client.get("/api/analyze/history").json()["items"]
        self.assertEqual(history[0]["analysis_range"], {"start": 60.0, "end": 120.0})
        self.assertEqual(history[0]["transcript_source"], "youtube")

    def test_range_start_only_and_range_end_only(self):
        job, captured = self._run_range_analysis(range_start="02:00", duration=180.0)
        self.assertEqual(job["status"], "completed", job)
        data = self.client.get(f"/api/analyze/{job['analysis_id']}").json()
        self.assertEqual(data["analysis_range"], {"start": 120.0, "end": 180.0})
        self.assertTrue(all(seg["start"] >= 120.0 for seg in captured["transcript"]["segments"]))

        job2, captured2 = self._run_range_analysis(range_end=45, duration=120.0, transcript=_transcript(120.0))
        self.assertEqual(job2["status"], "completed", job2)
        data2 = self.client.get(f"/api/analyze/{job2['analysis_id']}").json()
        self.assertEqual(data2["analysis_range"], {"start": 0.0, "end": 45.0})
        self.assertEqual(len(captured2["transcript"]["segments"]), 5)
        self.assertTrue(all(seg["start"] < 45.0 for seg in captured2["transcript"]["segments"]))
        self.assertEqual(captured2["transcript"]["segments"][0]["start"], 0.0)
        self.assertEqual(captured2["transcript"]["segments"][-1]["end"], 50.0)

    def test_range_end_clamps_to_video_duration(self):
        job, captured = self._run_range_analysis(
            duration=120.0,
            range_start="01:40",
            range_end="05:00",
            transcript=_transcript(120.0),
        )
        self.assertEqual(job["status"], "completed", job)
        data = self.client.get(f"/api/analyze/{job['analysis_id']}").json()
        self.assertEqual(data["analysis_range"], {"start": 100.0, "end": 120.0})
        self.assertTrue(all(seg["start"] >= 100.0 and seg["end"] <= 120.0 for seg in captured["transcript"]["segments"]))

    def test_invalid_range_inputs_rejected_before_job(self):
        bad_bodies = [
            {"range_start": "abc"},
            {"range_start": "00:60"},
            {"range_start": "01:00:60"},
            {"range_start": -1},
            {"range_start": True},
            {"range_end": 0},
            {"range_end": -5},
            {"range_start": 60, "range_end": 60},
            {"range_start": 60, "range_end": 70},
            {"range_start": "01:00", "range_end": "01:10"},
        ]
        with patch("luna.app.external_url_problem", return_value=None):
            for body in bad_bodies:
                res = self.client.post("/api/analyze/start", json={
                    "url": "https://www.youtube.com/watch?v=abc123",
                    **body,
                })
                self.assertEqual(res.status_code, 400, (body, res.text))
        self.assertEqual(analyze_service._analyze_jobs, {})

    def test_range_post_metadata_failures(self):
        job, _ = self._run_range_analysis(duration=120.0, range_start=130, transcript=_transcript(120.0))
        self.assertEqual(job["status"], "failed")
        self.assertIn("Start time exceeds video duration.", job["error"])

        job, _ = self._run_range_analysis(duration=120.0, range_start=110, transcript=_transcript(120.0))
        self.assertEqual(job["status"], "failed")
        self.assertIn("Selected time range is shorter than 15 seconds.", job["error"])

        sparse = {
            "duration": 120.0,
            "segments": [
                {"start": 0.0, "end": 10.0, "text": "awal"},
                {"start": 100.0, "end": 120.0, "text": "akhir"},
            ],
        }
        job, _ = self._run_range_analysis(
            duration=120.0,
            range_start=20,
            range_end=40,
            transcript=sparse,
        )
        self.assertEqual(job["status"], "failed")
        self.assertIn("No speech segments found in the selected time range.", job["error"])

    def test_parse_range_value_formats(self):
        parse = analyze_service._parse_range_value
        self.assertIsNone(parse(None, "range_start"))
        self.assertIsNone(parse("  ", "range_start"))
        self.assertEqual(parse(" 180 ", "range_start"), 180.0)
        self.assertEqual(parse("90:00", "range_start"), 5400.0)
        self.assertEqual(parse("01:02", "range_start"), 62.0)
        self.assertEqual(parse("00:02:00", "range_start"), 120.0)
        for bad in ("abc", "01:60", "01:60:00", "1:2:3:4", True):
            with self.assertRaises(ValueError):
                parse(bad, "range_start")


class TestCustomTranscriptAnalysis(AnalyzeTestBase):
    def _upload(self, filename, content):
        res = self.client.post(
            "/api/analyze/upload-transcript",
            params={"filename": filename},
            content=content,
        )
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()["transcript_id"]

    def test_custom_srt_bypasses_transcription_and_cleans_staged_file(self):
        tid = self._upload(
            "episode.srt",
            b"1\n00:00:00,000 --> 00:00:10,000\nHalo semuanya\n\n"
            b"2\n00:00:10,000 --> 00:00:25,000\nTopik utama\n\n"
            b"3\n00:00:25,000 --> 00:00:40,000\nPenutup\n",
        )
        captured = {}

        def fake_highlights(transcript_arg, **kwargs):
            captured["transcript"] = transcript_arg
            return {"highlights": [{
                "start_time": 0.0, "end_time": 10.0, "peak_time": 1.0, "score": 88, "title": "Pembuka",
            }]}

        with (
            patch("luna.app.external_url_problem", return_value=None),
            patch.object(analyze_service, "probe_youtube_metadata", return_value={
                "id": "abc123",
                "title": "Podcast Manual",
                "channel": "Kanal",
                "duration": 0.0,
                "heatmap": [],
            }),
            patch.object(analyze_service, "fetch_native_transcript_only") as mock_fetch,
            patch.object(analyze_service, "download_audio_only") as mock_audio,
            patch.object(analyze_service, "transcribe_local") as mock_transcribe,
            patch.object(analyze_service, "get_highlights", side_effect=fake_highlights),
        ):
            res = self.client.post("/api/analyze/start", json={
                "url": "https://www.youtube.com/watch?v=abc123",
                "num_clips": 1,
                "custom_transcript_id": tid,
            })
            self.assertEqual(res.status_code, 200, res.text)
            job = self.wait_job(res.json()["job_id"])
        self.assertEqual(job["status"], "completed", job)
        mock_fetch.assert_not_called()
        mock_audio.assert_not_called()
        mock_transcribe.assert_not_called()
        self.assertEqual(len(captured["transcript"]["segments"]), 3)
        data = self.client.get(f"/api/analyze/{job['analysis_id']}").json()
        self.assertEqual(data["transcript_source"], "manual_srt")
        self.assertEqual(data["duration"], 40.0)
        self.assertIsNone(data["analysis_range"])
        self.assertEqual(len(data["transcript"]), 3)
        staged = os.path.join(self._tmp.name, "_analyses", "_transcripts", f"{tid}.json")
        self.assertFalse(os.path.exists(staged))

    def test_local_video_with_custom_transcript_allowed_for_youtube_provider(self):
        upload_id = "abcdef123456"
        up_dir = os.path.join(self._tmp.name, "_uploads", upload_id)
        os.makedirs(up_dir, exist_ok=True)
        path = os.path.join(up_dir, "local.mp4")
        with open(path, "wb") as fh:
            fh.write(b"video")
        tid = self._upload("notes.txt", b"[00:05] Satu\n[00:15] Dua\n[00:30] Tiga\n")
        with (
            patch("luna.app._safe_local_upload_path", return_value=path),
            patch.object(analyze_service, "transcribe_provider", return_value="youtube"),
            patch.object(analyze_service, "free_fast_mode", return_value=False),
            patch.object(analyze_service, "transcribe_local") as mock_transcribe,
            patch.object(analyze_service, "get_highlights", return_value=_highlights()),
            patch.object(analyze_service, "_probe_duration_safe", return_value=120.0),
        ):
            res = self.client.post("/api/analyze/start", json={
                "local_video_id": upload_id,
                "num_clips": 2,
                "custom_transcript_id": tid,
            })
            self.assertEqual(res.status_code, 200, res.text)
            job = self.wait_job(res.json()["job_id"])
        self.assertEqual(job["status"], "completed", job)
        mock_transcribe.assert_not_called()
        data = self.client.get(f"/api/analyze/{job['analysis_id']}").json()
        self.assertEqual(data["transcript_source"], "manual_txt")
        self.assertEqual(data["transcript"][0]["text"], "Satu")

    def test_custom_transcript_missing_or_without_video_source(self):
        with patch("luna.app.external_url_problem", return_value=None):
            res = self.client.post("/api/analyze/start", json={
                "url": "https://www.youtube.com/watch?v=abc123",
                "custom_transcript_id": "abcdef123456",
            })
        self.assertIn(res.status_code, (400, 404))
        self.assertIn("not found", res.json()["detail"].lower())

        res = self.client.post("/api/analyze/start", json={
            "url": "",
            "custom_transcript_id": "abcdef123456",
        })
        self.assertEqual(res.status_code, 400)
        self.assertIn("enter a video link", res.json()["detail"].lower())

    def test_custom_transcript_with_range_combined(self):
        lines = "\n".join(f"[{idx * 10 // 60:02d}:{idx * 10 % 60:02d}] kalimat {idx}" for idx in range(12))
        tid = self._upload("range.txt", lines.encode("utf-8"))
        captured = {}

        def fake_highlights(transcript_arg, **kwargs):
            captured["segments"] = transcript_arg["segments"]
            captured["heatmap"] = kwargs.get("heatmap")
            return {"highlights": [{
                "start_time": 60.0, "end_time": 90.0, "peak_time": 70.0, "score": 90, "title": "Tengah",
            }]}

        with (
            patch("luna.app.external_url_problem", return_value=None),
            patch.object(analyze_service, "probe_youtube_metadata", return_value={
                "id": "abc123",
                "title": "Range Manual",
                "duration": 120.0,
                "heatmap": [{"start": 0.0, "end": 60.0, "value": 0.3}, {"start": 60.0, "end": 120.0, "value": 0.9}],
            }),
            patch.object(analyze_service, "fetch_native_transcript_only") as mock_fetch,
            patch.object(analyze_service, "get_highlights", side_effect=fake_highlights),
        ):
            res = self.client.post("/api/analyze/start", json={
                "url": "https://www.youtube.com/watch?v=abc123",
                "num_clips": 1,
                "custom_transcript_id": tid,
                "range_start": "01:00",
                "range_end": "02:00",
            })
            self.assertEqual(res.status_code, 200, res.text)
            job = self.wait_job(res.json()["job_id"])
        self.assertEqual(job["status"], "completed", job)
        mock_fetch.assert_not_called()
        self.assertEqual(len(captured["segments"]), 6)
        self.assertTrue(all(seg["start"] >= 60.0 for seg in captured["segments"]))
        self.assertEqual(captured["heatmap"], [{"start": 60.0, "end": 120.0, "value": 0.9}])
        data = self.client.get(f"/api/analyze/{job['analysis_id']}").json()
        self.assertEqual(data["analysis_range"], {"start": 60.0, "end": 120.0})
        self.assertEqual(data["transcript_source"], "manual_txt")
        self.assertEqual(len(data["transcript"]), 12)


class TestMergedCompilation(AnalyzeTestBase):
    def _fake_crop_factory(self, captured, fail_idx=None):
        def fake_crop(source_path, highlights, **kwargs):
            captured.setdefault("crop_calls", []).append(highlights)
            out = []
            for idx, hl in enumerate(highlights):
                if fail_idx == idx:
                    out.append({**hl, "clip_url": None, "error": "boom"})
                    continue
                out_path = os.path.join(kwargs["out_dir"], f"short_{idx:02d}.mp4")
                with open(out_path, "wb") as fh:
                    fh.write(f"rendered-{idx}".encode())
                out.append({**hl, "clip_url": out_path, "start_time": hl["start_time"], "end_time": hl["end_time"]})
            return out
        return fake_crop

    def _create_three_clip_local_analysis(self):
        upload_id = "abcdef123456"
        up_dir = os.path.join(self._tmp.name, "_uploads", upload_id)
        os.makedirs(up_dir, exist_ok=True)
        path = os.path.join(up_dir, "sample.mp4")
        with open(path, "wb") as fh:
            fh.write(b"fake-video-bytes")
        aid = "bbbbbbbbbbbb"
        clips = []
        for idx, hl in enumerate(_three_highlights()["highlights"], start=1):
            clip = {
                "clip_id": f"clip_{idx}",
                "title": hl["title"],
                "start": hl["start_time"],
                "end": hl["end_time"],
                "original_start": hl["start_time"],
                "original_end": hl["end_time"],
                "duration": hl["end_time"] - hl["start_time"],
                "hook_time": hl["peak_time"],
                "score": int(hl["score"]),
                "reason": hl["caption"],
                "transcript_text": "",
                "key_quotes": [],
                "marked": False,
            }
            clips.append(clip)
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
            "transcript": [],
            "clips": clips,
            "created_at": "2026-12-21T00:00:00.000Z",
            "updated_at": "2026-12-21T00:00:00.000Z",
        })
        return aid, upload_id, path

    def test_merged_render_follows_request_order_saves_one_file_and_cleans_intermediates(self):
        aid, _upload_id, path = self._create_three_clip_local_analysis()
        captured = {}

        def fake_concat(clip_paths, out_path):
            captured["concat_paths"] = list(clip_paths)
            captured["exist_at_concat"] = [os.path.isfile(p) for p in clip_paths]
            with open(out_path, "wb") as fh:
                fh.write(b"merged-mp4")
            return out_path

        def fake_save(**kwargs):
            captured["vault_kwargs"] = kwargs
            files = [
                {
                    "filename": os.path.basename(item["file_path"]),
                    "url": f"/media-vault/AI-Clips/Picks/{os.path.basename(item['file_path'])}",
                }
                for item in kwargs["files_to_save"]
            ]
            return {"project_id": "proj_merged", "files": files}

        with (
            patch("luna.app._safe_local_upload_path", return_value=path),
            patch.object(analyze_service, "crop_highlights_local", side_effect=self._fake_crop_factory(captured)),
            patch.object(analyze_service, "_concat_rendered_clips", side_effect=fake_concat),
            patch("luna.app._save_project_to_vault", side_effect=fake_save),
        ):
            res = self.client.post(f"/api/analyze/{aid}/render-selected", json={
                "clip_ids": ["clip_3", "clip_1"],
                "aspect_ratio": "9:16",
                "workspace_name": "Analyze Picks",
                "render_mode": "merged",
                "compilation_title": "Top 3 Insights Podcast",
            })
            self.assertEqual(res.status_code, 200, res.text)
            job = self.wait_render_job(res.json()["job_id"])

        self.assertEqual(job["status"], "completed", job)
        self.assertEqual(job["render_mode"], "merged")
        self.assertEqual(job["workspace_id"], "proj_merged")
        self.assertEqual(len(job["results"]), 1)
        result = job["results"][0]
        self.assertEqual(result["clip_id"], "merged")
        self.assertEqual(result["merged_clip_ids"], ["clip_3", "clip_1"])
        self.assertEqual(result["title"], "Top 3 Insights Podcast")
        self.assertEqual(result["filename"], "Top_3_Insights_Podcast.mp4")
        self.assertEqual(result["duration"], 40.0)
        self.assertEqual(result["url"], "/media-vault/AI-Clips/Picks/Top_3_Insights_Podcast.mp4")
        self.assertEqual([h["start_time"] for h in captured["crop_calls"][0]], [70.0, 10.0])
        self.assertEqual(len(captured["concat_paths"]), 2)
        self.assertTrue(all(captured["exist_at_concat"]))
        for intermediate in captured["concat_paths"]:
            self.assertFalse(os.path.exists(intermediate))
        self.assertEqual(len(captured["vault_kwargs"]["files_to_save"]), 1)
        self.assertEqual(
            captured["vault_kwargs"]["files_to_save"][0]["file_path"],
            os.path.join(self._tmp.name, "_analyses", aid, "renders", job["job_id"], "Top_3_Insights_Podcast.mp4"),
        )

    def test_merged_validation_errors(self):
        aid, _upload_id, path = self.create_local_analysis()
        self.assertEqual(self.client.post(f"/api/analyze/{aid}/render-selected", json={
            "clip_ids": ["clip_1", "clip_2"],
            "render_mode": "weird",
        }).status_code, 400)
        self.assertEqual(self.client.post(f"/api/analyze/{aid}/render-selected", json={
            "clip_ids": ["clip_1"],
            "render_mode": "merged",
        }).status_code, 400)
        self.assertEqual(self.client.post(f"/api/analyze/{aid}/render-selected", json={
            "clip_ids": ["clip_1", "clip_2"],
            "render_mode": "merged",
            "aspect_ratio": "4:3",
        }).status_code, 400)
        too_many = [f"clip_{idx}" for idx in range(1, 17)]
        self.assertEqual(self.client.post(f"/api/analyze/{aid}/render-selected", json={
            "clip_ids": too_many,
            "render_mode": "merged",
        }).status_code, 400)
        self.assertEqual(self.client.post(f"/api/analyze/{aid}/render-selected", json={
            "clip_ids": ["clip_1", "clip_2"],
            "render_mode": "individual",
            "aspect_ratio": "9:16",
        }).status_code, 200)

        long_aid = "aaaaaaaaaaaa"
        analyze_service.save_analysis({
            "analysis_id": long_aid,
            "source_type": "local",
            "local_video_id": "abcdef123456",
            "video_title": "Long Video",
            "duration": 4000.0,
            "analysis_range": None,
            "transcript_source": "whisper",
            "heatmap": [],
            "transcript": [],
            "clips": [
                {
                    "clip_id": "clip_1", "title": "A", "start": 0.0, "end": 1000.0,
                    "original_start": 0.0, "original_end": 1000.0, "duration": 1000.0,
                    "hook_time": 0.0, "score": 80, "reason": "A", "transcript_text": "",
                    "key_quotes": [], "marked": False,
                },
                {
                    "clip_id": "clip_2", "title": "B", "start": 1000.0, "end": 2000.0,
                    "original_start": 1000.0, "original_end": 2000.0, "duration": 1000.0,
                    "hook_time": 1000.0, "score": 80, "reason": "B", "transcript_text": "",
                    "key_quotes": [], "marked": False,
                },
            ],
        })
        res = self.client.post(f"/api/analyze/{long_aid}/render-selected", json={
            "clip_ids": ["clip_1", "clip_2"],
            "render_mode": "merged",
        })
        self.assertEqual(res.status_code, 400)
        self.assertIn("1800", res.json()["detail"])

    def test_merged_fails_entirely_when_any_clip_fails(self):
        aid, _upload_id, path = self.create_local_analysis(clips=_three_highlights())
        captured = {}
        with (
            patch("luna.app._safe_local_upload_path", return_value=path),
            patch.object(
                analyze_service,
                "crop_highlights_local",
                side_effect=self._fake_crop_factory(captured, fail_idx=1),
            ),
            patch.object(analyze_service, "_concat_rendered_clips") as mock_concat,
            patch("luna.app._save_project_to_vault") as mock_save,
        ):
            res = self.client.post(f"/api/analyze/{aid}/render-selected", json={
                "clip_ids": ["clip_1", "clip_2"],
                "render_mode": "merged",
            })
            self.assertEqual(res.status_code, 200, res.text)
            job = self.wait_render_job(res.json()["job_id"])
        self.assertEqual(job["status"], "failed")
        self.assertIn("Failed to render clip clip_2", job["error"])
        self.assertIn("boom", job["error"])
        mock_concat.assert_not_called()
        mock_save.assert_not_called()

    def test_merged_title_sanitized_and_fallback(self):
        aid, _upload_id, path = self.create_local_analysis(clips=_three_highlights())
        captured = {}

        def fake_concat(clip_paths, out_path):
            with open(out_path, "wb") as fh:
                fh.write(b"merged")
            return out_path

        def fake_save(**kwargs):
            item = kwargs["files_to_save"][0]
            return {
                "project_id": "proj_title",
                "files": [{"filename": os.path.basename(item["file_path"]), "url": "/media-vault/x.mp4"}],
            }

        with (
            patch("luna.app._safe_local_upload_path", return_value=path),
            patch.object(analyze_service, "crop_highlights_local", side_effect=self._fake_crop_factory(captured)),
            patch.object(analyze_service, "_concat_rendered_clips", side_effect=fake_concat),
            patch("luna.app._save_project_to_vault", side_effect=fake_save),
        ):
            res = self.client.post(f"/api/analyze/{aid}/render-selected", json={
                "clip_ids": ["clip_1", "clip_2"],
                "render_mode": "merged",
                "compilation_title": "../Bad\x00/Title",
            })
            self.assertEqual(res.status_code, 200, res.text)
            job = self.wait_render_job(res.json()["job_id"])
            self.assertEqual(job["status"], "completed", job)
            result = job["results"][0]
            self.assertNotIn("/", result["title"])
            self.assertNotIn("\x00", result["title"])
            self.assertNotIn("/", result["filename"])

            res = self.client.post(f"/api/analyze/{aid}/render-selected", json={
                "clip_ids": ["clip_1", "clip_2"],
                "render_mode": "merged",
                "compilation_title": "   ",
            })
            self.assertEqual(res.status_code, 200, res.text)
            job = self.wait_render_job(res.json()["job_id"])
            self.assertEqual(job["status"], "completed", job)
            self.assertEqual(job["results"][0]["title"], "sample Compilation")
            self.assertEqual(job["results"][0]["filename"], "sample_Compilation.mp4")

    def test_concat_rendered_clips_filter_with_audio_and_silence(self):
        root = tempfile.mkdtemp(dir=self._tmp.name)
        clip_a = os.path.join(root, "a.mp4")
        clip_b = os.path.join(root, "b.mp4")
        clip_c = os.path.join(root, "c.mp4")
        for path in (clip_a, clip_b, clip_c):
            with open(path, "wb") as fh:
                fh.write(b"clip")
        out_path = os.path.join(root, "out.mp4")
        captured = {}

        def fake_run(cmd, timeout=None, cancel_event=None):
            captured["cmd"] = cmd
            captured["timeout"] = timeout
            with open(out_path, "wb") as fh:
                fh.write(b"merged")
            return None

        with (
            patch.object(analyze_service, "_probe_has_audio", side_effect=[True, False, True]),
            patch.object(analyze_service, "_probe_stream_duration_s", return_value=12.5),
            patch.object(analyze_service, "_get_encoder_flags", return_value=["-c:v", "libx264"]),
            patch.object(analyze_service, "_run_ffmpeg", side_effect=fake_run),
        ):
            result = analyze_service._concat_rendered_clips([clip_a, clip_b, clip_c], out_path)
        self.assertEqual(result, out_path)
        cmd = captured["cmd"]
        joined = " ".join(cmd)
        self.assertTrue(cmd[0] == "ffmpeg")
        input_indices = [idx for idx, token in enumerate(cmd) if token == "-i"]
        self.assertEqual([cmd[i + 1] for i in input_indices], [clip_a, clip_b, clip_c])
        graph = cmd[cmd.index("-filter_complex") + 1]
        for idx in range(3):
            self.assertIn(f"[{idx}:v:0]setpts=PTS-STARTPTS", graph)
        self.assertIn("asetpts=PTS-STARTPTS", graph)
        self.assertIn("anullsrc=r=48000:cl=stereo", graph)
        self.assertIn("atrim=start=0:end=12.500", graph)
        self.assertIn("concat=n=3:v=1:a=1[vout][aout]", graph)
        self.assertIn("-c:v libx264", joined)
        self.assertIn("-c:a aac -b:a 192k", joined)
        self.assertIn("-movflags +faststart", joined)
        self.assertIn("-pix_fmt yuv420p", joined)

    def test_concat_rendered_clips_without_any_audio(self):
        root = tempfile.mkdtemp(dir=self._tmp.name)
        clip_a = os.path.join(root, "a.mp4")
        clip_b = os.path.join(root, "b.mp4")
        for path in (clip_a, clip_b):
            with open(path, "wb") as fh:
                fh.write(b"clip")
        out_path = os.path.join(root, "out.mp4")
        captured = {}

        def fake_run(cmd, timeout=None, cancel_event=None):
            captured["cmd"] = cmd
            with open(out_path, "wb") as fh:
                fh.write(b"merged")
            return None

        with (
            patch.object(analyze_service, "_probe_has_audio", return_value=False),
            patch.object(analyze_service, "_get_encoder_flags", return_value=["-c:v", "libx264"]),
            patch.object(analyze_service, "_run_ffmpeg", side_effect=fake_run),
        ):
            analyze_service._concat_rendered_clips([clip_a, clip_b], out_path)
        cmd = captured["cmd"]
        graph = cmd[cmd.index("-filter_complex") + 1]
        self.assertNotIn("anullsrc", graph)
        self.assertIn("concat=n=2:v=1:a=0[vout]", graph)
        self.assertIn("-an", cmd)
        self.assertNotIn("-c:a", cmd)


if __name__ == "__main__":
    unittest.main()
