"""Kick downloads and VOD clipping, and reuse of cached video and audio between jobs. No network."""
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import luna.app as app_module
from luna import storage_manager
from luna.clipper import downloader, pipeline, transcriber

KICK_ID = "01a0251f-ef48-702d-9289-d66922da0e84"
KICK_URL = f"https://kick.com/xqc/videos/{KICK_ID}"
KICK_CLIP_URL = "https://kick.com/xqc/clips/clip_01KD4K5WBX9XHM7DJW9W7DQSAX"
YT_URL = "https://www.youtube.com/watch?v=abcdefghijk"


class TestKickLinks(unittest.TestCase):
    def test_host_detection(self):
        for url in (KICK_URL, "https://www.kick.com/xqc"):
            self.assertEqual(app_module.detect_platform(url), "kick")
            self.assertTrue(downloader.is_kick_url(url))
        for url in ("https://notkick.com/x", "https://kick.com.evil.example/x", "https://evil.example/?kick.com"):
            self.assertEqual(app_module.detect_platform(url), "unknown")
            self.assertFalse(downloader.is_kick_url(url))

    def test_cache_id(self):
        self.assertEqual(downloader.source_cache_id(YT_URL), "abcdefghijk")
        self.assertEqual(downloader.source_cache_id(KICK_URL.replace("01a0", "01A0")), KICK_ID)
        self.assertIsNone(downloader.source_cache_id("https://kick.com/xqc"))
        self.assertIsNone(downloader.source_cache_id(f"https://example.com/videos/{KICK_ID}"))

    def test_process_accepts_kick_downloads_and_clips_finished_vods(self):
        client = TestClient(app_module.app)
        with patch.object(app_module, "external_url_problem", return_value=None), \
                patch.object(app_module, "_worker_process"), \
                patch.dict(app_module.jobs):
            def post(url, action):
                return client.post("/api/process", json={"url": url, "action": action, "zero_api": True})

            self.assertEqual(post(KICK_URL, "type_yt_ai_clip").status_code, 200)
            live = post("https://kick.com/xqc", "type_yt_ai_clip")
            self.assertEqual(live.status_code, 400)
            self.assertIn("finished Kick VOD", live.json()["detail"])
            other = post(KICK_URL, "type_yt_video")
            self.assertEqual(other.status_code, 400)
            self.assertIn("downloaded as video or MP3", other.json()["detail"])
            for url in (KICK_URL, KICK_CLIP_URL):
                for action in ("type_kick_video", "type_kick_mp3"):
                    self.assertEqual(post(url, action).status_code, 200)
            clip = post(KICK_CLIP_URL, "type_yt_ai_clip")
            self.assertEqual(clip.status_code, 400)
            self.assertIn("downloaded in Studio", clip.json()["detail"])

    def test_kick_downloads_have_their_own_workspace_type(self):
        bucket = app_module.get_action_workspace_bucket
        self.assertEqual(bucket("type_kick_video"), "kick_video")
        self.assertEqual(bucket("type_kick_mp3"), "audio_mp3")
        # Clips made from a Kick VOD are still AI Clipper projects.
        self.assertEqual(bucket("type_yt_ai_clip", "kick"), "ai_clip")
        self.assertEqual(storage_manager.ACTION_CATEGORY_MAP["type_kick_video"], "06-Kick")
        self.assertIn("06-Kick", storage_manager.WORKSPACE_SUBDIRS)

    def test_kick_audio_uses_the_smallest_variant(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(downloader, "create_youtube_dl") as make:
            make.return_value.__enter__.return_value.extract_info.side_effect = RuntimeError("stop")
            with self.assertRaises(RuntimeError):
                downloader.download_audio_only(KICK_URL, out_dir=tmp)
        self.assertEqual(make.call_args.args[0]["format"], "bestaudio/worst")

    def test_mp3_uses_the_smallest_variant_only_for_kick(self):
        for url, expected in ((KICK_URL, "bestaudio/worst"),
                              (YT_URL, "bestaudio[format_note*=original]/bestaudio/ba*/best")):
            with tempfile.TemporaryDirectory() as tmp, patch.object(app_module, "create_youtube_dl") as make:
                make.return_value.__enter__.return_value.extract_info.side_effect = RuntimeError("stop")
                with self.assertRaises(RuntimeError):
                    app_module.download_mp3(url, tmp)
            self.assertEqual(make.call_args.args[0]["format"], expected)

    def test_section_files_are_named_after_the_vod(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(downloader, "create_youtube_dl") as make:
            ydl = make.return_value.__enter__.return_value
            ydl.extract_info.side_effect = RuntimeError("stop")
            ydl.download.side_effect = RuntimeError("stop")
            with self.assertRaises(RuntimeError):
                downloader.download_clip_sections(KICK_URL, [(0, 5)], out_dir=tmp)
        names = [str(c.args[0].get("outtmpl", "")) for c in make.call_args_list]
        self.assertTrue(any(f"section_{KICK_ID}_" in name for name in names), names)


class _PipelineCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.job = os.path.join(tmp.name, "job")
        self.cache = os.path.join(tmp.name, "_cache")
        os.makedirs(self.cache)
        self.stages = []

    def _touch(self, name):
        path = os.path.join(self.cache, name)
        with open(path, "wb") as fh:
            fh.write(b"x")
        return path

    def _run(self, url, *, captions=False, provider="auto", unavailable=None, **replace):
        segments = [{"start": i * 5.0, "end": i * 5.0 + 4.5, "text": f"kalimat {i}."} for i in range(200)]
        transcript = {"segments": segments, "duration": 1000.0}
        meta = {"id": downloader.source_cache_id(url), "duration": 1000}
        mocks = {
            "shared_video_cache_dir": MagicMock(return_value=self.cache),
            "_is_under_output_dir": MagicMock(return_value=True),
            "probe_youtube_metadata": MagicMock(return_value=meta),
            "get_last_download_info": MagicMock(return_value=meta),
            "transcribe_provider": MagicMock(return_value=provider),
            "speech_to_text_unavailable_reason": MagicMock(return_value=unavailable),
            "fetch_native_transcript_only": MagicMock(return_value=transcript if captions else None),
            "transcribe_local": MagicMock(return_value=transcript),
            "download_audio_only": MagicMock(return_value=os.path.join(self.cache, "source_a_audio.m4a")),
            "download_clip_sections": MagicMock(side_effect=RuntimeError("no sections")),
            "download_youtube_local": MagicMock(return_value=os.path.join(self.cache, "full.mp4")),
            "crop_highlights_local": MagicMock(side_effect=lambda _s, top, **_kw: [{**h, "clip_url": "/x.mp4"} for h in top]),
            **replace,
        }
        with patch.multiple(pipeline, **mocks):
            pipeline.generate_shorts(
                url, num_clips=1, fast_mode=True, zero_api=True, out_dir=self.job, on_status=self.stages.append
            )
        return mocks


class TestKickPipeline(_PipelineCase):
    def test_kick_uses_the_partial_flow(self):
        mocks = self._run(KICK_URL)
        self.assertIn("workflow_partial", self.stages)
        mocks["transcribe_local"].assert_called_once()
        mocks["download_clip_sections"].assert_called_once()

    def test_kick_stops_before_downloading_without_speech_to_text(self):
        for kwargs, message in (({"provider": "youtube"}, "no captions"), ({"unavailable": "no STT"}, "no STT")):
            probe = MagicMock()
            with self.assertRaisesRegex(RuntimeError, message):
                self._run(KICK_URL, probe_youtube_metadata=probe, **kwargs)
            probe.assert_not_called()


class TestSharedCache(_PipelineCase):
    def test_audio_goes_to_the_shared_cache(self):
        mocks = self._run(YT_URL, captions=True)
        self.assertEqual(mocks["download_audio_only"].call_args.kwargs["out_dir"], self.cache)

    def test_audio_stays_in_a_custom_folder(self):
        mocks = self._run(YT_URL, captions=True, _is_under_output_dir=MagicMock(return_value=False))
        self.assertEqual(mocks["download_audio_only"].call_args.kwargs["out_dir"], self.job)

    def test_cached_audio_is_reused(self):
        path = self._touch("source_abcdefghijk_audio.m4a")
        os.utime(path, (1, 1))
        with patch.object(downloader, "create_youtube_dl") as make:
            self.assertEqual(downloader.download_audio_only(YT_URL, out_dir=self.cache), path)
        make.assert_not_called()
        self.assertGreater(os.path.getmtime(path), 1)  # kept from being evicted first

    def test_reusing_audio_keeps_its_transcript_fresh(self):
        path = self._touch("source_abcdefghijk_audio.m4a")
        env = {"LOCAL_TRANSCRIBE_PROVIDER": "whisper", "LOCAL_OUTPUT_DIR": os.path.dirname(self.cache)}
        with patch.dict(os.environ, env):
            srt = transcriber._transcript_cache_path(path, "whisper", None)
            srt.write_text("1\n00:00:00,000 --> 00:00:02,000\nhalo semua\n", encoding="utf-8")
            os.utime(path, (1, 1))
            os.utime(srt, (2, 2))
            downloader.download_audio_only(YT_URL, out_dir=self.cache)
            with patch.object(transcriber, "_transcribe_local_whisper", side_effect=AssertionError("ran again")):
                result = transcriber.transcribe_local(path)
        self.assertEqual(result["segments"][0]["text"], "halo semua")

    def test_cached_full_video_skips_section_downloads(self):
        self._touch("source_abcdefghijk_1080p.mp4")
        mocks = self._run(YT_URL)
        mocks["download_clip_sections"].assert_not_called()
        mocks["download_audio_only"].assert_not_called()
        mocks["download_youtube_local"].assert_called_once()
        self.assertIn("workflow_full", self.stages)

    def test_a_smaller_cached_video_is_not_enough(self):
        self._touch("source_abcdefghijk_360p.mp4")
        self.assertIn("workflow_partial", self._run(YT_URL) and self.stages)


if __name__ == "__main__":
    unittest.main()
