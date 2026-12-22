"""Tests for the opt-in Antigravity CLI installer (network & subprocess mocked)."""

import io
import os
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

import tests  # noqa: F401  (sets LUNA_ALLOWED_HOSTS=testserver)
from fastapi.testclient import TestClient

from luna import app as app_module
from luna.app import app
from luna.clipper import antigravity_acp as acp


class _FakeResponse:
    def __init__(self, data=b"", status=200, url="https://antigravity.google/cli/install.sh", headers=None):
        self._buf = io.BytesIO(data)
        self.status = status
        self._url = url
        self.headers = headers or {}

    def geturl(self):
        return self._url

    def getcode(self):
        return self.status

    def read(self, n=-1):
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakePopen:
    def __init__(self, returncode=0, timeout=False, terminate_called=None):
        self.returncode = returncode
        self.timeout = timeout
        self.terminated = False
        self.killed = False
        self.pid = 5555

    def wait(self, timeout=None):
        if self.timeout:
            raise subprocess.TimeoutExpired("installer", timeout or 0)
        return self.returncode

    def poll(self):
        return None if self.timeout else self.returncode

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


class _InstallTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        with acp._INSTALL_LOCK:
            acp._INSTALL_JOBS.clear()
            acp._INSTALL_ACTIVE_JOB = None
        acp.set_env_persister(None)
        env = patch.dict(os.environ, {"ANTIGRAVITY_DATA_DIR": self.tmp.name, "ANTIGRAVITY_BIN": ""})
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self):
        with acp._INSTALL_LOCK:
            acp._INSTALL_JOBS.clear()
            acp._INSTALL_ACTIVE_JOB = None
        acp.set_env_persister(None)
        os.environ.pop("ANTIGRAVITY_BIN", None)


class TestSupportAndScan(_InstallTestBase):
    def test_install_supported_windows_posix_and_unknown(self):
        with patch.object(acp, "_is_windows", return_value=True), patch.object(
            acp.sys, "platform", "win32"
        ), patch.object(acp, "_install_shell", return_value="powershell"):
            self.assertTrue(acp.is_install_supported())
        with patch.object(acp, "_is_windows", return_value=True), patch.object(
            acp, "_install_shell", return_value=None
        ):
            self.assertFalse(acp.is_install_supported())
        with patch.object(acp, "_is_windows", return_value=False), patch.object(
            acp.sys, "platform", "darwin"
        ), patch.object(acp, "_install_shell", return_value="bash"):
            self.assertTrue(acp.is_install_supported())
        with patch.object(acp, "_is_windows", return_value=False), patch.object(
            acp.sys, "platform", "freebsd12"
        ), patch.object(acp, "_install_shell", return_value="bash"):
            self.assertFalse(acp.is_install_supported())

    def test_install_shell_detection(self):
        with patch.object(acp, "_is_windows", return_value=True), patch.object(
            acp.shutil, "which", side_effect=lambda n: "/bin/pwsh" if n == "pwsh" else None
        ):
            self.assertEqual(acp._install_shell(), "pwsh")
        with patch.object(acp, "_is_windows", return_value=False), patch.object(
            acp.shutil, "which", side_effect=lambda n: "/bin/bash" if n == "bash" else None
        ):
            self.assertEqual(acp._install_shell(), "bash")

    def test_installer_urls_and_command_without_iex(self):
        with patch.object(acp, "_is_windows", return_value=True), patch.object(
            acp, "_install_shell", return_value="powershell"
        ):
            self.assertEqual(acp._platform_key(), "windows")
            self.assertEqual(acp._INSTALL_URLS["windows"], "https://antigravity.google/cli/install.ps1")
            cmd = acp._installer_command("/tmp/x.ps1")
            self.assertEqual(cmd, [
                "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "/tmp/x.ps1",
            ])
            self.assertFalse(any("iex" in part.lower() or "invoke-expression" in part.lower() for part in cmd))
        with patch.object(acp, "_is_windows", return_value=False), patch.object(
            acp, "_install_shell", return_value="bash"
        ):
            cmd = acp._installer_command("/tmp/x.sh")
            self.assertEqual(cmd, ["bash", "/tmp/x.sh"])

    def test_default_candidates_and_post_install_scan(self):
        fake = os.path.join(self.tmp.name, "agy")
        with open(fake, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\n")
        os.chmod(fake, 0o755)
        with patch.object(acp, "_default_binary_candidates", return_value=[fake]), patch.object(
            acp.shutil, "which", return_value=None
        ):
            self.assertEqual(acp._scan_installed_binary(), fake)
            with patch.object(acp, "antigravity_bin", return_value=""):
                self.assertEqual(acp.resolve_binary(), fake)
        os.chmod(fake, 0o644)
        with patch.object(acp, "_default_binary_candidates", return_value=[fake]), patch.object(
            acp.shutil, "which", return_value=None
        ):
            self.assertIsNone(acp._scan_installed_binary())

    def test_windows_candidates_use_env_paths(self):
        with patch.object(acp, "_is_windows", return_value=True), patch.dict(
            os.environ, {"LOCALAPPDATA": r"C:\Users\u\AppData\Local", "USERPROFILE": r"C:\Users\u"}
        ):
            candidates = acp._default_binary_candidates()
        self.assertIn(os.path.join(r"C:\Users\u\AppData\Local", "agy", "bin", "agy.exe"), candidates)
        self.assertIn(os.path.join(r"C:\Users\u", ".local", "bin", "agy.exe"), candidates)

    def test_status_exposes_install_flags_without_breaking_existing_keys(self):
        with patch.object(acp, "resolve_binary", return_value=None), patch.object(
            acp, "is_install_supported", return_value=True
        ), patch.object(acp, "is_install_running", return_value=False):
            status = acp.get_status("default")
        self.assertFalse(status["binary_found"])
        self.assertTrue(status["install_supported"])
        self.assertFalse(status["install_running"])
        for key in ("binary_path", "active_profile", "profiles", "authenticated_hint", "error"):
            self.assertIn(key, status)


class TestDownloadAndRun(_InstallTestBase):
    def _seed_job(self, job_id="abcdef123456"):
        with acp._INSTALL_LOCK:
            acp._INSTALL_JOBS[job_id] = {
                "job_id": job_id,
                "status": "running",
                "stage": "starting",
                "message": "starting",
                "binary_path": None,
            }
            acp._INSTALL_ACTIVE_JOB = job_id
        return job_id

    def test_download_accepts_small_https_script(self):
        with patch.object(
            acp.urllib.request, "urlopen", return_value=_FakeResponse(b"#!/bin/sh\necho hi\n")
        ) as urlopen:
            script = acp._download_install_script(acp._INSTALL_URLS["posix"])
        self.assertEqual(script, b"#!/bin/sh\necho hi\n")
        self.assertEqual(urlopen.call_args.kwargs.get("timeout"), acp._INSTALL_DOWNLOAD_TIMEOUT_S)

    def test_download_rejects_empty_oversize_http_and_non_https_redirect(self):
        cases = [
            _FakeResponse(b"   \n"),
            _FakeResponse(b"x" * (acp._INSTALL_DOWNLOAD_MAX_BYTES + 1)),
            _FakeResponse(b"x", status=500),
            _FakeResponse(b"x", url="http://antigravity.google/cli/install.sh"),
            _FakeResponse(b"", headers={"Content-Length": str(acp._INSTALL_DOWNLOAD_MAX_BYTES + 1)}),
        ]
        for response in cases:
            with patch.object(acp.urllib.request, "urlopen", return_value=response):
                with self.assertRaises(acp.AntigravityError):
                    acp._download_install_script(acp._INSTALL_URLS["posix"])

    def test_job_success_downloads_runs_scans_persists_and_cleans_temp(self):
        job_id = self._seed_job()
        persisted = []
        captured = {}

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            captured["script_path"] = cmd[-1]
            self.assertTrue(os.path.isfile(cmd[-1]))
            return _FakePopen(returncode=0)

        with patch.object(acp, "_download_install_script", return_value=b"#!/bin/sh\necho ok\n"), patch.object(
            acp, "_platform_key", return_value="posix"
        ), patch.object(acp, "_is_windows", return_value=False), patch.object(
            acp, "_install_shell", return_value="bash"
        ), patch.object(
            acp.subprocess, "Popen", side_effect=fake_popen
        ) as popen, patch.object(
            acp, "_scan_installed_binary", return_value="/home/u/.local/bin/agy"
        ):
            acp._run_installer_job(job_id, acp._INSTALL_URLS["posix"], persister=persisted.append)
        self.assertEqual(popen.call_count, 1)
        self.assertNotIn("shell", captured["kwargs"])
        self.assertEqual(captured["cmd"][0], "bash")
        self.assertFalse(os.path.exists(captured["script_path"]))
        self.assertEqual(persisted, [{"ANTIGRAVITY_BIN": "/home/u/.local/bin/agy"}])
        self.assertEqual(os.environ.get("ANTIGRAVITY_BIN"), "/home/u/.local/bin/agy")
        job = acp.get_install_job(job_id)
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["stage"], "done")
        self.assertTrue(job["binary_found"])
        self.assertEqual(job["binary_path"], "/home/u/.local/bin/agy")
        self.assertFalse(acp.is_install_running())

    def test_job_download_failure_sets_safe_error_and_cleans_up(self):
        job_id = self._seed_job()
        with patch.object(acp, "_download_install_script", side_effect=RuntimeError("network secret token")):
            acp._run_installer_job(job_id, acp._INSTALL_URLS["posix"])
        job = acp.get_install_job(job_id)
        self.assertEqual(job["status"], "error")
        self.assertEqual(job["stage"], "error")
        self.assertIn("mengunduh", job["message"])
        self.assertNotIn("secret token", job["message"])
        self.assertNotIn("Traceback", job["message"])

    def test_job_nonzero_exit_is_error_and_temp_removed(self):
        job_id = self._seed_job()
        captured = {}

        def fake_popen(cmd, **kwargs):
            captured["script_path"] = cmd[-1]
            return _FakePopen(returncode=2)

        with patch.object(acp, "_download_install_script", return_value=b"script"), patch.object(
            acp, "_is_windows", return_value=False
        ), patch.object(acp, "_install_shell", return_value="bash"), patch.object(
            acp.subprocess, "Popen", side_effect=fake_popen
        ):
            acp._run_installer_job(job_id, acp._INSTALL_URLS["posix"])
        job = acp.get_install_job(job_id)
        self.assertEqual(job["status"], "error")
        self.assertIn("Instalasi gagal", job["message"])
        self.assertFalse(os.path.exists(captured["script_path"]))

    def test_job_timeout_terminates_tree_and_removes_temp(self):
        job_id = self._seed_job()
        proc = _FakePopen(timeout=True)
        captured = {}

        def fake_popen(cmd, **kwargs):
            captured["script_path"] = cmd[-1]
            return proc

        with patch.object(acp, "_download_install_script", return_value=b"script"), patch.object(
            acp, "_is_windows", return_value=False
        ), patch.object(acp, "_install_shell", return_value="bash"), patch.object(
            acp.subprocess, "Popen", side_effect=fake_popen
        ), patch.object(acp, "_terminate_tree") as terminate:
            acp._run_installer_job(job_id, acp._INSTALL_URLS["posix"])
        terminate.assert_called_once_with(proc)
        job = acp.get_install_job(job_id)
        self.assertEqual(job["status"], "error")
        self.assertIn("batas waktu", job["message"])
        self.assertFalse(os.path.exists(captured["script_path"]))

    def test_job_exit_zero_without_binary_is_error_with_guidance(self):
        job_id = self._seed_job()
        with patch.object(acp, "_download_install_script", return_value=b"script"), patch.object(
            acp, "_is_windows", return_value=False
        ), patch.object(acp, "_install_shell", return_value="bash"), patch.object(
            acp.subprocess, "Popen", return_value=_FakePopen(returncode=0)
        ), patch.object(acp, "_scan_installed_binary", return_value=None):
            acp._run_installer_job(job_id, acp._INSTALL_URLS["posix"])
        job = acp.get_install_job(job_id)
        self.assertEqual(job["status"], "error")
        self.assertIn("Binary Path manual", job["message"])
        self.assertFalse(job["binary_found"])

    def test_job_persist_failure_reports_found_path(self):
        job_id = self._seed_job()

        def broken_persister(_updates):
            raise OSError("read-only .env")

        with patch.object(acp, "_download_install_script", return_value=b"script"), patch.object(
            acp, "_is_windows", return_value=False
        ), patch.object(acp, "_install_shell", return_value="bash"), patch.object(
            acp.subprocess, "Popen", return_value=_FakePopen(returncode=0)
        ), patch.object(acp, "_scan_installed_binary", return_value="/home/u/.local/bin/agy"):
            acp._run_installer_job(job_id, acp._INSTALL_URLS["posix"], persister=broken_persister)
        job = acp.get_install_job(job_id)
        self.assertEqual(job["status"], "error")
        self.assertIn("/home/u/.local/bin/agy", job["message"])
        self.assertIn("ANTIGRAVITY_BIN", job["message"])
        self.assertEqual(job["binary_path"], "/home/u/.local/bin/agy")

    def test_persist_uses_existing_app_env_writer(self):
        job_id = self._seed_job()
        base_dir = patch.object(app_module, "BASE_DIR", self.tmp.name)
        base_dir.start()
        self.addCleanup(base_dir.stop)
        with patch.object(acp, "_download_install_script", return_value=b"script"), patch.object(
            acp, "_is_windows", return_value=False
        ), patch.object(acp, "_install_shell", return_value="bash"), patch.object(
            acp.subprocess, "Popen", return_value=_FakePopen(returncode=0)
        ), patch.object(acp, "_scan_installed_binary", return_value="/opt/agy"):
            acp._run_installer_job(job_id, acp._INSTALL_URLS["posix"], persister=app_module._update_env_file)
        self.assertEqual(acp.get_install_job(job_id)["status"], "done")
        with open(os.path.join(self.tmp.name, ".env"), encoding="utf-8") as fh:
            self.assertIn("ANTIGRAVITY_BIN=/opt/agy", fh.read())
        self.assertEqual(os.environ.get("ANTIGRAVITY_BIN"), "/opt/agy")

    def test_start_install_single_lock_unsupported_and_job_id_validation(self):
        with patch.object(acp, "is_install_supported", return_value=False):
            with self.assertRaises(acp.AntigravityError) as ctx:
                acp.start_install()
            self.assertIn("tidak didukung", str(ctx.exception))

        gate = threading.Event()
        started = threading.Event()

        def slow_download(_url):
            started.set()
            gate.wait(timeout=5)
            return b"script"

        with patch.object(acp, "is_install_supported", return_value=True), patch.object(
            acp, "_platform_key", return_value="posix"
        ), patch.object(acp, "_download_install_script", side_effect=slow_download):
            first = acp.start_install(persister=lambda _u: None)
            self.assertTrue(started.wait(timeout=2))
            self.assertTrue(acp.is_install_running())
            with self.assertRaises(acp.AntigravityError) as ctx:
                acp.start_install(persister=lambda _u: None)
            self.assertIn("sedang berjalan", str(ctx.exception))
            gate.set()
            deadline = __import__("time").time() + 5
            while acp.is_install_running() and __import__("time").time() < deadline:
                __import__("time").sleep(0.02)
        self.assertTrue(first["ok"])
        self.assertRegex(first["job_id"], r"^[a-f0-9]{8,32}$")

        for bad in ("", "abc", "ABCDEF123456", "../abcdef12", "a" * 33, "abcdef12zz"):
            with self.assertRaises(ValueError):
                acp.get_install_job(bad)
        self.assertIsNone(acp.get_install_job("abcdef123456"))


class TestInstallRoutes(_InstallTestBase):
    def setUp(self):
        super().setUp()
        os.environ["LUNA_ALLOWED_HOSTS"] = "testserver,localhost,127.0.0.1,[::1]"
        self.client = TestClient(app)

    def test_install_route_unsupported_returns_400(self):
        with patch.object(acp, "is_install_supported", return_value=False):
            res = self.client.post("/api/antigravity/install", json={})
        self.assertEqual(res.status_code, 400)
        self.assertIn("tidak didukung", res.json()["detail"])

    def test_install_route_starts_job_and_returns_contract(self):
        job = {
            "ok": True,
            "job_id": "a1b2c3d4e5f6",
            "status": "running",
            "stage": "starting",
            "message": "Memulai instalasi Antigravity CLI...",
            "binary_found": False,
            "binary_path": None,
        }
        with patch.object(acp, "is_install_supported", return_value=True), patch.object(
            acp, "start_install", return_value=job
        ) as start:
            res = self.client.post("/api/antigravity/install", json={})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), job)
        self.assertTrue(callable(start.call_args[0][0]))

    def test_install_route_maps_conflict_to_409(self):
        with patch.object(acp, "is_install_supported", return_value=True), patch.object(
            acp, "start_install", side_effect=acp.AntigravityError("Instalasi Antigravity CLI sedang berjalan.")
        ):
            res = self.client.post("/api/antigravity/install", json={})
        self.assertEqual(res.status_code, 409)
        self.assertIn("sedang berjalan", res.json()["detail"])

    def test_install_status_validates_job_id_and_returns_job(self):
        res = self.client.get("/api/antigravity/install/not-hex!!")
        self.assertEqual(res.status_code, 400)
        res = self.client.get("/api/antigravity/install/abc")
        self.assertEqual(res.status_code, 400)
        res = self.client.get("/api/antigravity/install/" + "a" * 33)
        self.assertEqual(res.status_code, 400)
        res = self.client.get("/api/antigravity/install/abcdef123456")
        self.assertEqual(res.status_code, 404)

        with acp._INSTALL_LOCK:
            acp._INSTALL_JOBS["abcdef123456"] = {
                "job_id": "abcdef123456",
                "status": "running",
                "stage": "installing",
                "message": "Menjalankan installer resmi Antigravity CLI...",
                "binary_path": None,
            }
        res = self.client.get("/api/antigravity/install/abcdef123456")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {
            "job_id": "abcdef123456",
            "status": "running",
            "stage": "installing",
            "message": "Menjalankan installer resmi Antigravity CLI...",
            "binary_found": False,
            "binary_path": None,
        })

    def test_status_route_includes_install_supported_and_running(self):
        with patch.object(acp, "resolve_binary", return_value=None), patch.object(
            acp, "is_install_supported", return_value=True
        ), patch.object(acp, "is_install_running", return_value=False):
            res = self.client.get("/api/antigravity/status")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data["install_supported"])
        self.assertFalse(data["install_running"])
        self.assertFalse(data["binary_found"])


if __name__ == "__main__":
    unittest.main()
