import os
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from luna import app as luna_app, ffmpeg_setup
from luna.clipper import clipper, downloader, pipeline, transcriber


def _make_video_mp4(path: str, duration: float = 2.0, width: int = 320, height: int = 180) -> None:
    assert ffmpeg_setup.ensure_ffmpeg()
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate=24:duration={duration}",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=16000:duration={duration}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", path,
        ],
        check=True,
    )


def _make_audio_only_mp4(path: str, duration: float = 2.0) -> None:
    assert ffmpeg_setup.ensure_ffmpeg()
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=16000:duration={duration}",
            "-vn", "-c:a", "aac", path,
        ],
        check=True,
    )


class TestClipVideoIntegrity(unittest.TestCase):
    def test_probe_has_video_distinguishes_video_and_audio_only_mp4(self):
        with tempfile.TemporaryDirectory() as tmp:
            vid_path = os.path.join(tmp, "valid.mp4")
            aud_path = os.path.join(tmp, "audio_only.mp4")
            _make_video_mp4(vid_path, duration=1.5)
            _make_audio_only_mp4(aud_path, duration=1.5)

            self.assertTrue(clipper._probe_has_video(vid_path))
            self.assertFalse(clipper._probe_has_video(aud_path))
            self.assertFalse(clipper._probe_has_video(os.path.join(tmp, "missing.mp4")))

    def test_encode_maps_video_stream_and_rejects_audio_only_software_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_path = os.path.join(tmp, "src.mp4")
            aud_only_stub = os.path.join(tmp, "aud_stub.mp4")
            out_path = os.path.join(tmp, "out.mp4")
            _make_video_mp4(src_path, duration=2.0)
            _make_audio_only_mp4(aud_only_stub, duration=2.0)

            recorded_cmds = []

            def fake_ffmpeg_writes_audio_only(cmd, **_kwargs):
                recorded_cmds.append(list(cmd))
                shutil.copyfile(aud_only_stub, cmd[-1])

            with patch("luna.clipper.clipper._run_ffmpeg", side_effect=fake_ffmpeg_writes_audio_only):
                with self.assertRaises(RuntimeError) as ctx:
                    clipper._encode(
                        src_path, 0.0, 1.5, "", ["-c:v", "libx264"], out_path,
                        None, 320, 180,
                    )

            self.assertIn("no video stream", str(ctx.exception))
            self.assertFalse(os.path.exists(out_path))
            self.assertEqual(len(recorded_cmds), 1)
            cmd = recorded_cmds[0]
            map_indices = [i for i, tok in enumerate(cmd) if tok == "-map"]
            mapped_targets = [cmd[i + 1] for i in map_indices]
            self.assertIn("0:v:0", mapped_targets)
            self.assertIn("0:a?", mapped_targets)

    def test_encode_falls_back_to_libx264_when_hardware_encode_outputs_no_video(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_path = os.path.join(tmp, "src.mp4")
            aud_only_stub = os.path.join(tmp, "aud_stub.mp4")
            valid_stub = os.path.join(tmp, "valid_stub.mp4")
            out_path = os.path.join(tmp, "out_hw.mp4")
            _make_video_mp4(src_path, duration=2.0)
            _make_audio_only_mp4(aud_only_stub, duration=1.5)
            _make_video_mp4(valid_stub, duration=1.5)

            seen_encoders = []

            def fake_ffmpeg_hw_then_sw(cmd, **_kwargs):
                cv = cmd[cmd.index("-c:v") + 1]
                seen_encoders.append(cv)
                if cv == "h264_amf":
                    shutil.copyfile(aud_only_stub, cmd[-1])
                else:
                    shutil.copyfile(valid_stub, cmd[-1])

            with patch("luna.clipper.clipper._run_ffmpeg", side_effect=fake_ffmpeg_hw_then_sw):
                clipper._encode(
                    src_path, 0.0, 1.5, "", ["-c:v", "h264_amf", "-quality", "speed"],
                    out_path, None, 320, 180,
                )

            self.assertEqual(seen_encoders, ["h264_amf", "libx264"])
            self.assertTrue(os.path.isfile(out_path))
            self.assertTrue(clipper._probe_has_video(out_path))

    def test_download_clip_sections_retries_when_reuse_returns_audio_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            aud_only_stub = os.path.join(tmp, "aud_stub.mkv")
            valid_stub = os.path.join(tmp, "valid_stub.mp4")
            _make_audio_only_mp4(aud_only_stub, duration=3.0)
            _make_video_mp4(valid_stub, duration=3.0)

            events = []

            class FakeYDL:
                def __init__(self, opts):
                    self.opts = opts

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def extract_info(self, url, download=False):
                    if not download:
                        return {
                            "id": "vid12345678",
                            "title": "Demo",
                            "duration": 600.0,
                            "formats": [{"format_id": "22", "url": "https://example.test/v.mp4"}],
                        }
                    events.append(("extract_download", "external_downloader_args" in self.opts))
                    out_p = self.opts["outtmpl"].replace("%(ext)s", "mkv").replace("%%", "%")
                    shutil.copyfile(valid_stub, out_p)
                    return {"id": "vid12345678", "title": "Demo", "duration": 600.0}

                def process_video_result(self, info, download=True):
                    events.append(("reuse_download", True))
                    out_p = self.opts["outtmpl"].replace("%(ext)s", "mkv").replace("%%", "%")
                    shutil.copyfile(aud_only_stub, out_p)
                    return info

            with (
                patch.object(downloader, "create_youtube_dl", side_effect=lambda opts, **kw: FakeYDL(opts)),
                patch.object(downloader, "sync_section_offset", side_effect=lambda p, ref, rs: rs),
            ):
                sections = downloader.download_clip_sections(
                    "https://youtu.be/vid12345678",
                    [(10.0, 20.0)],
                    fmt="1080",
                    out_dir=tmp,
                    duration=600.0,
                    padding=2.0,
                )

            self.assertEqual(len(sections), 1)
            self.assertTrue(clipper._probe_has_video(sections[0]["path"]))
            self.assertIn(("reuse_download", True), events)
            self.assertIn(("extract_download", True), events)

    def test_download_clip_sections_raises_and_cleans_up_if_all_retries_lack_video(self):
        with tempfile.TemporaryDirectory() as tmp:
            aud_only_stub = os.path.join(tmp, "aud_stub.mp4")
            _make_audio_only_mp4(aud_only_stub, duration=3.0)

            seen_ext_dl = []

            class AlwaysAudioYDL:
                def __init__(self, opts):
                    self.opts = opts

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def extract_info(self, url, download=False):
                    if not download:
                        return None
                    seen_ext_dl.append("external_downloader_args" in self.opts)
                    out_p = self.opts["outtmpl"].replace("%(ext)s", "mp4").replace("%%", "%")
                    shutil.copyfile(aud_only_stub, out_p)
                    return {"id": "vid12345678", "title": "Demo", "duration": 600.0}

            with patch.object(downloader, "create_youtube_dl", side_effect=lambda opts, **kw: AlwaysAudioYDL(opts)):
                with self.assertRaises(RuntimeError) as ctx:
                    downloader.download_clip_sections(
                        "https://youtu.be/vid12345678",
                        [(10.0, 20.0)],
                        fmt="1080",
                        out_dir=tmp,
                        duration=600.0,
                        padding=2.0,
                    )

            self.assertIn("no video stream", str(ctx.exception))
            self.assertEqual(seen_ext_dl, [True, False])
            leftovers = [f for f in os.listdir(tmp) if f.startswith("section_")]
            self.assertEqual(leftovers, [])

    def test_download_audio_only_low_bitrate_retries_m4a_fallback_on_403(self):
        with tempfile.TemporaryDirectory() as tmp:
            seen_formats = []

            class FallbackAudioYDL:
                def __init__(self, opts):
                    self.opts = opts

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def extract_info(self, url, download=False):
                    seen_formats.append(self.opts.get("format"))
                    if len(seen_formats) == 1:
                        raise RuntimeError("HTTP Error 403: Forbidden")
                    out_p = self.opts["outtmpl"].replace("%(id)s", "vid12345678").replace("%(ext)s", "m4a")
                    with open(out_p, "wb") as fh:
                        fh.write(b"audio-ok")
                    return {
                        "id": "vid12345678",
                        "title": "Demo",
                        "requested_downloads": [{"filepath": out_p}],
                    }

            with patch.object(downloader, "create_youtube_dl", side_effect=lambda opts, **kw: FallbackAudioYDL(opts)):
                res_path = downloader.download_audio_only(
                    "https://youtu.be/vid12345678",
                    out_dir=tmp,
                    low_bitrate=True,
                )

            self.assertTrue(os.path.isfile(res_path))
            self.assertEqual(
                seen_formats,
                [
                    "bestaudio[abr<=70]/worstaudio/bestaudio",
                    "bestaudio[ext=m4a]/bestaudio[format_note*=original]/bestaudio/best",
                ],
            )


class TestAudioDownloadStageAndProgressSync(unittest.TestCase):
    def setUp(self):
        self.job_id = "test_stage_sync_job"
        luna_app.jobs[self.job_id] = {
            "id": self.job_id,
            "action": "type_yt_ai_clip",
            "status": "processing",
            "stage": "downloading",
            "stage_detail": "",
            "progress": 20.0,
            "step_progress": 0.0,
            "download_speed": "",
            "download_eta": "",
            "download_frags": "",
            "cancelled": False,
        }

    def tearDown(self):
        luna_app.jobs.pop(self.job_id, None)

    def test_pipeline_emits_transcript_found_before_downloading_audio_signals(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_audio = os.path.join(tmp, "aud.m4a")
            fake_sec = os.path.join(tmp, "sec.mp4")
            fake_out = os.path.join(tmp, "short_01.mp4")
            for p in (fake_audio, fake_sec, fake_out):
                with open(p, "wb") as f:
                    f.write(b"ok")

            fake_transcript = {
                "language": "id",
                "duration": 1800.0,
                "segments": [{"start": 100.0, "end": 120.0, "text": "lucu banget"}],
                "words": [],
            }
            stages = []

            with (
                patch.object(pipeline, "_extract_youtube_video_id", return_value="abcDEF12345"),
                patch.object(pipeline, "_resolve_local_path", return_value=None),
                patch.object(pipeline, "probe_youtube_metadata", return_value={"id": "abcDEF12345", "duration": 1800.0, "heatmap": []}),
                patch.object(pipeline, "fetch_native_transcript_only", return_value=fake_transcript),
                patch.object(pipeline, "should_fetch_audio", return_value=True),
                patch.object(pipeline, "download_audio_only", return_value=fake_audio) as mock_dl_aud,
                patch.object(pipeline, "get_highlights", return_value={"highlights": [{"start_time": 100.0, "end_time": 120.0, "score": 90, "title": "Moment"}]}),
                patch.object(pipeline, "download_clip_sections", return_value=[{"path": fake_sec, "start": 94.0, "end": 126.0}]),
                patch.object(pipeline, "crop_highlights_local", return_value=[{"start_time": 100.0, "end_time": 120.0, "score": 90, "title": "Moment", "clip_url": fake_out}]),
            ):
                pipeline.generate_shorts(
                    "https://youtu.be/abcDEF12345",
                    num_clips=1,
                    fast_mode=True,
                    zero_api=True,
                    on_status=stages.append,
                    out_dir=tmp,
                )

            mock_dl_aud.assert_called_once()
            self.assertIn("transcript_found", stages)
            self.assertIn("downloading_audio_signals", stages)
            self.assertNotIn("extracting_audio", stages)
            self.assertLess(stages.index("transcript_found"), stages.index("downloading_audio_signals"))

    def test_pipeline_emits_extracting_audio_when_no_native_subs(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_audio = os.path.join(tmp, "aud.m4a")
            fake_sec = os.path.join(tmp, "sec.mp4")
            fake_out = os.path.join(tmp, "short_01.mp4")
            for p in (fake_audio, fake_sec, fake_out):
                with open(p, "wb") as f:
                    f.write(b"ok")

            fake_transcript = {
                "language": "id",
                "duration": 1800.0,
                "segments": [{"start": 100.0, "end": 120.0, "text": "hasil whisper"}],
                "words": [],
            }
            stages = []

            with (
                patch.object(pipeline, "_extract_youtube_video_id", return_value="abcDEF12345"),
                patch.object(pipeline, "_resolve_local_path", return_value=None),
                patch.object(pipeline, "probe_youtube_metadata", return_value={"id": "abcDEF12345", "duration": 1800.0, "heatmap": []}),
                patch.object(pipeline, "fetch_native_transcript_only", return_value=None),
                patch("luna.clipper.config.transcribe_provider", return_value="auto"),
                patch.object(pipeline, "speech_to_text_unavailable_reason", return_value=None),
                patch.object(pipeline, "should_fetch_audio", return_value=True),
                patch.object(pipeline, "download_audio_only", return_value=fake_audio),
                patch.object(pipeline, "transcribe_local", return_value=fake_transcript),
                patch.object(pipeline, "get_highlights", return_value={"highlights": [{"start_time": 100.0, "end_time": 120.0, "score": 90, "title": "Moment"}]}),
                patch.object(pipeline, "download_clip_sections", return_value=[{"path": fake_sec, "start": 94.0, "end": 126.0}]),
                patch.object(pipeline, "crop_highlights_local", return_value=[{"start_time": 100.0, "end_time": 120.0, "score": 90, "title": "Moment", "clip_url": fake_out}]),
            ):
                pipeline.generate_shorts(
                    "https://youtu.be/abcDEF12345",
                    num_clips=1,
                    fast_mode=True,
                    zero_api=True,
                    on_status=stages.append,
                    out_dir=tmp,
                )

            self.assertIn("extracting_audio", stages)
            self.assertNotIn("downloading_audio_signals", stages)
            self.assertNotIn("transcript_found", stages)

    def test_progress_hook_bounds_progress_during_audio_stages(self):
        hook = luna_app.create_progress_hook(self.job_id)

        luna_app.jobs[self.job_id]["stage"] = "downloading_audio_signals"
        hook({
            "status": "downloading",
            "downloaded_bytes": 500_000,
            "total_bytes": 1_000_000,
            "speed": 2_000_000,
            "eta": 1,
        })
        job = luna_app.jobs[self.job_id]
        self.assertEqual(job["progress"], 57.0)
        self.assertEqual(job["step_progress"], 50.0)
        self.assertIn("MB/s", job["download_speed"])

        hook({"status": "finished"})
        self.assertEqual(job["progress"], 62.0)
        self.assertEqual(job["step_progress"], 100.0)
        self.assertEqual(job["download_speed"], "")

        luna_app.jobs[self.job_id]["stage"] = "extracting_audio"
        luna_app.jobs[self.job_id]["progress"] = 35.0
        luna_app.jobs[self.job_id]["step_progress"] = 0.0
        hook({
            "status": "downloading",
            "downloaded_bytes": 500_000,
            "total_bytes": 1_000_000,
            "speed": 512_000,
            "eta": 1,
        })
        self.assertEqual(job["progress"], 37.5)
        self.assertEqual(job["step_progress"], 50.0)
        self.assertIn("KB/s", job["download_speed"])

        hook({"status": "finished"})
        self.assertEqual(job["progress"], 40.0)
        self.assertEqual(job["step_progress"], 100.0)
        self.assertEqual(job["download_speed"], "")

    def test_pipeline_emits_downloading_when_fast_mode_switches_to_workflow_full(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_src = os.path.join(tmp, "source.mp4")
            fake_out = os.path.join(tmp, "short_01.mp4")
            for p in (fake_src, fake_out):
                with open(p, "wb") as f:
                    f.write(b"ok")

            fake_transcript = {
                "language": "id",
                "duration": 180.0,
                "segments": [{"start": 10.0, "end": 40.0, "text": "short video"}],
                "words": [],
            }
            stages = []

            with (
                patch.object(pipeline, "_extract_youtube_video_id", return_value="abcDEF12345"),
                patch.object(pipeline, "_resolve_local_path", return_value=None),
                patch.object(pipeline, "probe_youtube_metadata", return_value={"id": "abcDEF12345", "duration": 180.0, "heatmap": []}),
                patch.object(pipeline, "download_youtube_local", return_value=fake_src) as mock_dl,
                patch.object(pipeline, "transcribe_local", return_value=fake_transcript),
                patch.object(pipeline, "get_highlights", return_value={"highlights": [{"start_time": 10.0, "end_time": 40.0, "score": 90, "title": "Moment"}]}),
                patch.object(pipeline, "crop_highlights_local", return_value=[{"start_time": 10.0, "end_time": 40.0, "score": 90, "title": "Moment", "clip_url": fake_out}]),
            ):
                pipeline.generate_shorts(
                    "https://youtu.be/abcDEF12345",
                    num_clips=1,
                    fast_mode=True,
                    zero_api=True,
                    on_status=stages.append,
                    out_dir=tmp,
                )

            mock_dl.assert_called_once()
            self.assertIn("workflow_full", stages)
            self.assertIn("downloading", stages)
            self.assertLess(stages.index("workflow_full"), stages.index("downloading"))

    def test_worker_on_status_transitions_stage_details_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            snapshots = []

            def fake_generate_shorts(*_args, on_status=None, **_kwargs):
                for st in ("workflow_full", "downloading", "preparing_audio", "uploading", "transcribing_groq"):
                    on_status(st)
                    j = luna_app.jobs[self.job_id]
                    snapshots.append((st, j["stage"], j["stage_detail"], j["use_partial_flow"]))
                return {"clips": [], "transcript": None, "summary": ""}

            req = luna_app.ProcessRequest(
                url="https://youtu.be/abcDEF12345",
                action="type_yt_ai_clip",
                workspace_name="StageSync",
                fast_mode=True,
                num_clips=1,
            )
            luna_app.jobs[self.job_id].update({
                "use_partial_flow": True,
                "logs": [],
                "analysis_mode": "local",
                "output_dir": tmp,
            })

            with (
                patch.object(luna_app, "OUTPUT_DIR", tmp),
                patch.object(luna_app, "generate_shorts", side_effect=fake_generate_shorts),
                patch.object(luna_app, "_save_project_to_vault", return_value=[]),
            ):
                luna_app._worker_process(self.job_id, req)

            by_emitted = {emitted: (stage, detail, use_partial) for emitted, stage, detail, use_partial in snapshots}
            self.assertEqual(by_emitted["workflow_full"], ("downloading", "Downloading source video...", False))
            self.assertEqual(by_emitted["downloading"], ("downloading", "Downloading source video...", False))
            self.assertEqual(by_emitted["preparing_audio"], ("preparing_audio", "Preparing audio track with FFmpeg...", False))
            self.assertEqual(by_emitted["uploading"], ("uploading", "Uploading audio for transcription...", False))
            self.assertEqual(by_emitted["transcribing_groq"][0], "transcribing_groq")
            self.assertIn("Transcribing audio with", by_emitted["transcribing_groq"][1])

    def test_cloud_transcribers_emit_preparing_audio_instead_of_extracting_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            media_path = os.path.join(tmp, "source.mp4")
            with open(media_path, "wb") as f:
                f.write(b"fake")

            def fake_extract(_src, dst):
                with open(dst, "wb") as out:
                    out.write(b"ogg")

            # Groq
            groq_stages = []
            groq_resp = MagicMock(duration=10.0, segments=[{"start": 0.0, "end": 2.0, "text": "hi"}], words=[])
            groq_client = MagicMock()
            groq_client.audio.transcriptions.create.return_value = groq_resp
            with (
                patch("luna.clipper.config.require_groq_key", return_value="gsk_test"),
                patch.object(transcriber, "_extract_compressed_audio", side_effect=fake_extract),
                patch("openai.OpenAI", return_value=groq_client),
            ):
                transcriber._transcribe_local_groq(media_path, on_status=groq_stages.append)
            self.assertIn("preparing_audio", groq_stages)
            self.assertNotIn("extracting_audio", groq_stages)
            self.assertIn("uploading", groq_stages)

            # ElevenLabs
            el_stages = []
            el_resp = MagicMock(status_code=200)
            el_resp.json.return_value = {"text": "hi", "words": [{"text": "hi", "start": 0.0, "end": 0.5, "type": "word"}]}
            with (
                patch("luna.clipper.config.require_elevenlabs_key", return_value="el_test"),
                patch.object(transcriber, "_extract_compressed_audio", side_effect=fake_extract),
                patch("requests.post", return_value=el_resp),
            ):
                transcriber._transcribe_local_elevenlabs(media_path, on_status=el_stages.append)
            self.assertIn("preparing_audio", el_stages)
            self.assertNotIn("extracting_audio", el_stages)
            self.assertIn("uploading", el_stages)

            # Gemini
            gem_stages = []
            uploaded = MagicMock(name="files/demo", state=MagicMock(name="ACTIVE"))
            uploaded.state.name = "ACTIVE"
            gem_client = MagicMock()
            gem_client.files.upload.return_value = uploaded
            gem_resp = MagicMock(text='{"duration": 10.0, "segments": [{"start": 0.0, "end": 2.0, "text": "hi"}]}')
            def fake_run_ff(cmd):
                with open(cmd[-1], "wb") as out:
                    out.write(b"mp3")
            with (
                patch.object(transcriber, "require_gemini_key", return_value="gem_test"),
                patch.object(transcriber, "_run_ffmpeg", side_effect=fake_run_ff),
                patch.object(transcriber, "_split_audio_chunks", return_value=[]),
                patch("luna.clipper.llm.build_gemini_client", return_value=gem_client),
                patch("luna.clipper.llm.gemini_generate_with_fallback", return_value=gem_resp),
            ):
                transcriber._transcribe_local_gemini(media_path, on_status=gem_stages.append)
            self.assertIn("preparing_audio", gem_stages)
            self.assertNotIn("extracting_audio", gem_stages)
            self.assertIn("uploading", gem_stages)
            self.assertIn("transcribing_gemini", gem_stages)

    def test_js_stage_sync_contracts_for_audio_download(self):
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        js_path = os.path.join(root, "luna", "assets", "ui", "app.js")
        with open(js_path, encoding="utf-8") as fh:
            js = fh.read()
        for token in (
            "downloading_audio_signals",
            "stage === 'extracting_audio'",
            "Downloading audio...",
            "Audio Analysis",
            "Downloading Audio",
            "preparing_audio",
            "Preparing Audio",
            "Uploading Audio",
            "Checking captions...",
        ):
            self.assertIn(token, js)
        # Ensure syntax of app.js is valid when node is available
        if shutil.which("node"):
            check_src = "const fs=require('fs'); new Function(fs.readFileSync(process.argv[1],'utf8'));"
            res = subprocess.run(["node", "-e", check_src, js_path], capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, msg=res.stderr)


if __name__ == "__main__":
    unittest.main()
