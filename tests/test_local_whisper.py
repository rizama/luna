import os
import sys
import tempfile
import types
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from luna.clipper import transcriber

NO_KEYS = {"GROQ_API_KEY": "", "ELEVENLABS_API_KEY": "", "GEMINI_API_KEY": ""}


class FakeModel:
    """Stands in for faster_whisper.WhisperModel: one segment per call, at 1-2 s of the input."""

    instances = []

    def __init__(self, name, device, compute_type):
        self.device = device
        self.calls = []
        FakeModel.instances.append(self)

    def transcribe(self, audio, **kwargs):
        self.calls.append(audio)
        if self.device == "cuda":
            raise RuntimeError("Library libcublas.so.12 is not found or cannot be loaded")
        word = SimpleNamespace(word="halo", start=1.0, end=2.0)
        seg = SimpleNamespace(start=1.0, end=2.0, text=" halo ", words=[word])
        return iter([seg]), SimpleNamespace(duration=600.0)


def _fake_ffmpeg(cmd, timeout=None, cancel_event=None):
    with open(cmd[-1], "wb") as f:
        f.write(b"wav")


class SpeechToTextAvailabilityTests(unittest.TestCase):
    def test_auto_without_keys_or_whisper_explains_both_ways_out(self):
        env = {"LOCAL_TRANSCRIBE_PROVIDER": "auto", **NO_KEYS}
        with patch.dict(os.environ, env), patch.object(transcriber, "_whisper_installed", return_value=False):
            reason = transcriber.speech_to_text_unavailable_reason()
        self.assertIn("Settings", reason)
        self.assertIn("requirements-whisper.txt", reason)

    def test_guidance_fits_the_240_character_job_error_on_every_os(self):
        cases = (
            ({"LOCAL_TRANSCRIBE_PROVIDER": "auto", **NO_KEYS}, "auto"),
            ({"LOCAL_TRANSCRIBE_PROVIDER": "whisper"}, "whisper"),
        )
        for venv_python in (".venv/bin/python", ".venv\\Scripts\\python.exe"):
            hint = transcriber.WHISPER_INSTALL_HINT.replace(transcriber._VENV_PYTHON, venv_python)
            for env, label in cases:
                with self.subTest(os=venv_python, provider=label), patch.dict(os.environ, env), \
                        patch.object(transcriber, "WHISPER_INSTALL_HINT", hint), \
                        patch.object(transcriber, "_whisper_installed", return_value=False):
                    reason = transcriber.speech_to_text_unavailable_reason()
                self.assertLessEqual(len(reason), 240)
                self.assertTrue(reason.endswith("then restart Luna."))

    def test_auto_with_a_cloud_key_needs_no_whisper(self):
        env = {"LOCAL_TRANSCRIBE_PROVIDER": "auto", **NO_KEYS, "GROQ_API_KEY": "k"}
        with patch.dict(os.environ, env), patch.object(transcriber, "_whisper_installed", return_value=False):
            self.assertIsNone(transcriber.speech_to_text_unavailable_reason())

    def test_installed_whisper_is_available(self):
        env = {"LOCAL_TRANSCRIBE_PROVIDER": "auto", **NO_KEYS}
        with patch.dict(os.environ, env), patch.object(transcriber, "_whisper_installed", return_value=True):
            self.assertIsNone(transcriber.speech_to_text_unavailable_reason())

    def test_auto_transcription_fails_with_the_guidance_instead_of_an_import_error(self):
        env = {"LOCAL_TRANSCRIBE_PROVIDER": "auto", **NO_KEYS}
        with patch.dict(os.environ, env), \
                patch.object(transcriber, "_whisper_installed", return_value=False), \
                patch.object(transcriber, "_try_fetch_native_youtube_subtitles", return_value=None), \
                patch.object(transcriber, "_transcribe_local_whisper") as run, \
                tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RuntimeError, "requirements-whisper.txt"):
                transcriber.transcribe_local(os.path.join(tmp, "a.m4a"), video_url="https://example.test/v")
        run.assert_not_called()


class DeviceResolutionTests(unittest.TestCase):
    def test_configured_device_wins(self):
        with patch.dict(os.environ, {"LOCAL_WHISPER_DEVICE": "cpu"}):
            self.assertEqual(transcriber._resolve_device(), "cpu")

    def test_auto_uses_ctranslate2_not_torch(self):
        ct2 = types.ModuleType("ctranslate2")
        ct2.get_cuda_device_count = lambda: 1
        with patch.dict(os.environ, {"LOCAL_WHISPER_DEVICE": "auto"}), \
                patch.dict(sys.modules, {"ctranslate2": ct2, "torch": None}), \
                patch.object(transcriber, "_preload_pip_cuda_libs"), \
                patch("ctypes.CDLL"):
            self.assertEqual(transcriber._resolve_device(), "cuda")

    def test_gpu_without_cuda_libraries_falls_back_to_cpu(self):
        ct2 = types.ModuleType("ctranslate2")
        ct2.get_cuda_device_count = lambda: 1
        with patch.dict(os.environ, {"LOCAL_WHISPER_DEVICE": "auto"}), \
                patch.dict(sys.modules, {"ctranslate2": ct2}), \
                patch.object(transcriber, "_preload_pip_cuda_libs"), \
                patch("ctypes.CDLL", side_effect=OSError("missing")):
            self.assertEqual(transcriber._resolve_device(), "cpu")

    def test_windows_adds_each_wheel_bin_folder_to_the_dll_search_path(self):
        import ctypes  # noqa: F401  (ctypes picks its platform code from os.name on first import)

        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "bin"))
            fake_pkg = types.ModuleType("nvidia.cublas")
            fake_pkg.__path__ = [tmp]
            handles = []
            with patch.dict(sys.modules, {"nvidia": types.ModuleType("nvidia"), "nvidia.cublas": fake_pkg}), \
                    patch.object(transcriber.os, "name", "nt"), \
                    patch.object(transcriber.os, "add_dll_directory", side_effect=lambda d: handles.append(d) or d, create=True), \
                    patch.object(transcriber, "_DLL_DIR_HANDLES", []) as kept:
                transcriber._preload_pip_cuda_libs()
            self.assertEqual(handles, [os.path.join(tmp, "bin")])
            self.assertEqual(kept, handles)

    def test_no_gpu_means_cpu(self):
        ct2 = types.ModuleType("ctranslate2")
        ct2.get_cuda_device_count = lambda: 0
        with patch.dict(os.environ, {"LOCAL_WHISPER_DEVICE": "auto"}), patch.dict(sys.modules, {"ctranslate2": ct2}):
            self.assertEqual(transcriber._resolve_device(), "cpu")


class WhisperDeviceSettingTests(unittest.TestCase):
    def test_cpu_only_never_probes_the_gpu(self):
        with patch.dict(os.environ, {"LOCAL_WHISPER_DEVICE": "cpu"}), \
                patch.object(transcriber, "_cuda_usable") as probe:
            self.assertEqual(transcriber._resolve_device(), "cpu")
        probe.assert_not_called()

    def test_gpu_only_without_a_usable_gpu_says_how_to_fix_it(self):
        with patch.dict(os.environ, {"LOCAL_WHISPER_DEVICE": "cuda"}), \
                patch.object(transcriber, "_cuda_usable", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "nvidia-cublas-cu12"):
                transcriber._resolve_device()

    def test_gpu_only_does_not_fall_back_to_cpu(self):
        FakeModel.instances = []
        fw = types.ModuleType("faster_whisper")
        fw.WhisperModel = FakeModel
        with patch.dict(sys.modules, {"faster_whisper": fw}), \
                patch.dict(os.environ, {"LOCAL_WHISPER_DEVICE": "cuda"}), \
                patch.object(transcriber, "_cuda_usable", return_value=True), \
                patch.object(transcriber, "_probe_media_duration", return_value=300.0):
            with self.assertRaisesRegex(RuntimeError, "libcublas"):
                transcriber._transcribe_local_whisper("/media/short.m4a")
        self.assertEqual([m.device for m in FakeModel.instances], ["cuda"])

    def test_unknown_env_value_means_auto(self):
        from luna.clipper.config import local_whisper_device

        with patch.dict(os.environ, {"LOCAL_WHISPER_DEVICE": "tpu"}):
            self.assertEqual(local_whisper_device(), "auto")

    def test_settings_api_saves_and_validates_the_device(self):
        from fastapi.testclient import TestClient

        from luna.app import app
        from luna.clipper.config import local_whisper_device

        client = TestClient(app)
        with tempfile.TemporaryDirectory() as tmp, patch("luna.app.BASE_DIR", tmp), patch.dict(os.environ):
            self.assertEqual(client.post("/api/settings", json={"whisper_device": "cpu"}).status_code, 200)
            self.assertEqual(local_whisper_device(), "cpu")
            self.assertEqual(client.get("/api/settings").json()["whisper_device"], "cpu")
            with open(os.path.join(tmp, ".env"), encoding="utf-8") as f:
                self.assertIn("LOCAL_WHISPER_DEVICE=cpu", f.read())
            self.assertEqual(client.post("/api/settings", json={"whisper_device": "tpu"}).status_code, 400)
            self.assertEqual(local_whisper_device(), "cpu")


class ChunkedWhisperTests(unittest.TestCase):
    def setUp(self):
        FakeModel.instances = []
        fw = types.ModuleType("faster_whisper")
        fw.WhisperModel = FakeModel
        patcher = patch.dict(sys.modules, {"faster_whisper": fw})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, duration, device="cpu"):
        with patch.object(transcriber, "_probe_media_duration", return_value=duration), \
                patch.object(transcriber, "_run_ffmpeg", side_effect=_fake_ffmpeg), \
                patch.object(transcriber, "_resolve_device", return_value=device), \
                patch.dict(os.environ, {"LOCAL_WHISPER_DEVICE": "auto"}):
            return transcriber._transcribe_local_whisper("/media/long.m4a")

    def test_long_audio_is_transcribed_in_windows_with_offsets(self):
        result = self._run(1500.0)
        model = FakeModel.instances[-1]
        self.assertEqual(len(model.calls), 3)
        self.assertNotIn("/media/long.m4a", model.calls)
        self.assertEqual([s["start"] for s in result["segments"]], [1.0, 601.0, 1201.0])
        self.assertEqual([w["end"] for w in result["words"]], [2.0, 602.0, 1202.0])
        self.assertEqual(result["duration"], 1800.0)

    def test_short_audio_is_one_pass_over_the_original_file(self):
        result = self._run(300.0)
        self.assertEqual(FakeModel.instances[-1].calls, ["/media/long.m4a"])
        self.assertEqual(len(result["segments"]), 1)

    def test_failing_gpu_retries_on_cpu(self):
        result = self._run(300.0, device="cuda")
        self.assertEqual([m.device for m in FakeModel.instances], ["cuda", "cpu"])
        self.assertEqual(len(result["segments"]), 1)

    def test_gpu_without_float16_support_retries_on_cpu(self):
        # Older cards such as the GTX 10 series reject compute_type="float16" with ValueError.
        def model(name, device, compute_type):
            if compute_type == "float16":
                raise ValueError("Requested float16 compute type, but the target device does not support it")
            return FakeModel(name, device, compute_type)

        sys.modules["faster_whisper"].WhisperModel = model
        result = self._run(300.0, device="cuda")
        self.assertEqual([m.device for m in FakeModel.instances], ["cpu"])
        self.assertEqual(len(result["segments"]), 1)


class LanguageDetectionTests(unittest.TestCase):
    """The language comes from several pieces of speech, not from the first 30 seconds of audio."""

    RATE = 16000

    def _run(self, windows):
        """Transcribe one window per entry; an entry lists the language of each 30 s of speech in it."""
        langs = sorted({lang for window in windows for lang in window} | {"pt"})
        queue = list(windows)
        used = []

        class Model:
            def __init__(self, *args, **kwargs):
                pass

            def detect_language(self, audio):
                lang = langs[int(audio[0])]
                return lang, 0.9, [(lang, 0.9)]

            def transcribe(self, audio, **kwargs):
                used.append(kwargs["language"])
                seg = SimpleNamespace(start=1.0, end=2.0, text="halo", words=[])
                # What faster-whisper reports when it has to guess from the intro.
                return iter([seg]), SimpleNamespace(duration=600.0, language="pt", language_probability=0.65)

        def decode_audio(path):
            # 30 seconds of intro that is not speech, then the speech.
            intro = np.full(30 * self.RATE, langs.index("pt"), dtype="float32")
            return np.concatenate(
                [intro] + [np.full(30 * self.RATE, langs.index(lang), dtype="float32") for lang in queue.pop(0)]
            )

        def get_speech_timestamps(audio):
            return [{"start": 30 * self.RATE, "end": len(audio)}] if len(audio) > 30 * self.RATE else []

        fw = types.ModuleType("faster_whisper")
        fw.WhisperModel = Model
        audio_mod = types.ModuleType("faster_whisper.audio")
        audio_mod.decode_audio = decode_audio
        vad_mod = types.ModuleType("faster_whisper.vad")
        vad_mod.get_speech_timestamps = get_speech_timestamps
        modules = {"faster_whisper": fw, "faster_whisper.audio": audio_mod, "faster_whisper.vad": vad_mod}
        with patch.dict(sys.modules, modules), \
                patch.object(transcriber, "_probe_media_duration", return_value=600.0 * len(windows)), \
                patch.object(transcriber, "_run_ffmpeg", side_effect=_fake_ffmpeg), \
                patch.object(transcriber, "_resolve_device", return_value="cpu"):
            transcriber._transcribe_local_whisper("/media/stream.m4a")
        return used

    def test_intro_without_speech_does_not_decide_the_language(self):
        self.assertEqual(self._run([["id"]]), ["id"])

    def test_one_odd_piece_is_outvoted_and_the_language_is_kept(self):
        self.assertEqual(self._run([["en", "id", "id", "id"], ["en"]]), ["id", "id"])

    def test_window_without_speech_leaves_the_language_open(self):
        self.assertEqual(self._run([[], ["id"], ["en"]]), [None, "id", "id"])


if __name__ == "__main__":
    unittest.main()
