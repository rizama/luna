"""Tests for the Antigravity ACP provider, routes, settings and preflight."""

import io
import json
import os
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

import tests  # noqa: F401  (sets LUNA_ALLOWED_HOSTS=testserver)
from fastapi.testclient import TestClient

from luna import app as app_module
from luna.app import _missing_ai_clip_api_keys, app
from luna.clipper import antigravity_acp as acp
from luna.clipper import highlights, llm
from luna.clipper.config import (
    antigravity_bin,
    antigravity_model,
    antigravity_profile,
    antigravity_timeout_s,
)


class _ScriptChannel:
    """Pipe-like channel: writes go to a list, reads come from a scripted queue."""

    def __init__(self, incoming=None):
        self.incoming = list(incoming or [])
        self.pos = 0
        self.buffer = bytearray()
        self.closed = False
        self.sleep_on_empty = 0.0

    def readable(self):
        return True

    def write(self, data):
        self.buffer.extend(data)
        return len(data)

    def flush(self):
        pass

    def read1(self, _n=4096):
        if self.pos < len(self.incoming):
            line = self.incoming[self.pos]
            self.pos += 1
            return line.encode("utf-8") + b"\n"
        if self.sleep_on_empty:
            __import__("time").sleep(self.sleep_on_empty)
        return b""

    def read(self, _n=-1):
        return self.read1(_n)

    def close(self):
        self.closed = True


class _LiveStdout:
    """Chunked pipe stand-in that stays open after writing its chunks."""

    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.closed = False
        self._stop = threading.Event()

    def read(self, _n=1024):
        if self.chunks:
            return self.chunks.pop(0)
        self._stop.wait(2.0)
        return b""

    def close(self):
        self.closed = True
        self._stop.set()


class _LoginProc:
    """Minimal interactive `agy login --no-browser` child: prints a URL, waits for code."""

    def __init__(self, url="https://accounts.google.com/o/oauth2/auth?state=1", exit_code=0, lines=None):
        self.stdin = _ScriptChannel()
        text = lines if lines is not None else (
            "Open this link in a browser to log in with Google:\n\n"
            f"  {url}\n\n"
            "Then paste the authorization code, or the full URL of the page you land on, and press Enter:\n"
        )
        self.stdout = io.BytesIO(text.encode("utf-8"))
        self.returncode = None
        self.exit_code = exit_code
        self.terminated = False
        self.killed = False
        self.pid = 4243

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.stdin.buffer:
            self.returncode = self.exit_code
            return self.returncode
        raise subprocess.TimeoutExpired("antigravity-login", timeout or 0)

    def terminate(self):
        self.terminated = True
        self.returncode = 0

    def kill(self):
        self.killed = True
        self.returncode = -9


class _FakeProc:
    """Minimal Popen stand-in with scripted stdout."""

    def __init__(self, stdout_lines=None, returncode=None):
        self.stdin = _ScriptChannel()
        self.stdout = _ScriptChannel(stdout_lines or [])
        self.stderr = io.BytesIO(b"")
        self.returncode = returncode
        self.terminated = False
        self.killed = False
        self.pid = 4242

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.returncode = 0
        return 0

    def terminate(self):
        self.terminated = True
        self.returncode = 0

    def kill(self):
        self.killed = True
        self.returncode = -9


def _ok(req_id, result):
    return json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result})


def _err(req_id, message, code=-1):
    return json.dumps({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


def _chunk(text, session="s-1"):
    return json.dumps({
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": session,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": text},
            },
        },
    })


_SCRIPT_OK = [
    _ok(1, {"protocolVersion": 1}),
    _ok(2, {"sessionId": "s-1"}),
    _chunk('{"clips": []}'),
    _ok(3, {"stopReason": "end_turn"}),
]


def _requests(proc):
    raw = bytes(proc.stdin.buffer).decode("utf-8")
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


class TestProfileAndConfig(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {"ANTIGRAVITY_DATA_DIR": tmp.name})
        env.start()
        self.addCleanup(env.stop)

    def test_profile_validation(self):
        self.assertEqual(acp.normalize_profile(""), "default")
        self.assertEqual(acp.normalize_profile("Work_1-a"), "Work_1-a")
        for bad in ("../x", "a/b", "x" * 33, "bad name", "ä"):
            with self.assertRaises(ValueError):
                acp.normalize_profile(bad)

    def test_profile_folders_are_isolated_per_name(self):
        acp.ensure_profile("work")
        dirs = acp.profile_dirs("work")
        self.assertTrue(os.path.isdir(dirs["gemini_dir"]))
        self.assertTrue(os.path.isdir(dirs["app_data_dir"]))
        self.assertNotIn("private", dirs["gemini_dir"])
        self.assertIn("work", acp.list_profiles())
        self.assertEqual(acp.list_profiles()[0], "default")

    def test_binary_resolution_priority(self):
        with patch("luna.clipper.antigravity_acp.antigravity_bin", return_value="/custom/agy"):
            with patch("luna.clipper.antigravity_acp.os.path.isfile", return_value=True), patch(
                "luna.clipper.antigravity_acp.os.access", return_value=True
            ):
                self.assertEqual(acp.resolve_binary(), "/custom/agy")
        with patch("luna.clipper.antigravity_acp.antigravity_bin", return_value=""):
            with patch("luna.clipper.antigravity_acp.shutil.which", side_effect=lambda n: "/bin/agy" if n == "agy" else None):
                self.assertEqual(acp.resolve_binary(), "/bin/agy")
            with patch("luna.clipper.antigravity_acp.shutil.which", side_effect=lambda n: None):
                self.assertIsNone(acp.resolve_binary())

    def test_config_getters_read_environment(self):
        with patch.dict(os.environ, {
            "ANTIGRAVITY_BIN": "/x/agy",
            "ANTIGRAVITY_MODEL": "m1",
            "ANTIGRAVITY_PROFILE": "team",
            "ANTIGRAVITY_TIMEOUT_S": "45",
        }):
            self.assertEqual(antigravity_bin(), "/x/agy")
            self.assertEqual(antigravity_model(), "m1")
            self.assertEqual(antigravity_profile(), "team")
            self.assertEqual(antigravity_timeout_s(), 45)
        with patch.dict(os.environ, {"ANTIGRAVITY_TIMEOUT_S": "oops"}):
            self.assertEqual(antigravity_timeout_s(), 120)


class TestAcpClient(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp
        env = patch.dict(os.environ, {"ANTIGRAVITY_DATA_DIR": tmp.name, "ANTIGRAVITY_BIN": "/fake/agy", "ANTIGRAVITY_PROFILE": "default"})
        env.start()
        self.addCleanup(env.stop)

    def _complete(self, proc, **kwargs):
        with patch.object(acp.subprocess, "Popen", return_value=proc) as popen:
            result = acp.complete("hello", binary="/fake/agy", **kwargs)
        return result, popen

    def _client(self, proc, cancel_event=None, timeout_s=5.0):
        with patch.object(acp.subprocess, "Popen", return_value=proc):
            client, _name, deadline = acp._start_client(
                "default", "", cancel_event, timeout_s, binary="/fake/agy"
            )
        return client, deadline

    def test_complete_returns_streamed_text_and_builds_isolated_command(self):
        proc = _FakeProc(_SCRIPT_OK)
        result, popen = self._complete(proc)
        self.assertEqual(result, '{"clips": []}')
        cmd = popen.call_args[0][0]
        self.assertEqual(cmd[:3], ["/fake/agy", "acp", "--stdio"])
        gemini_arg = next(arg for arg in cmd if arg.startswith("--gemini-dir="))
        self.assertTrue(os.path.isabs(gemini_arg.split("=", 1)[1]))
        self.assertIn("default", gemini_arg)
        self.assertIn("--app-data-dir=app-data", cmd)
        self.assertIn("cwd", popen.call_args[1])
        self.assertEqual([m["method"] for m in _requests(proc)], ["initialize", "session/new", "session/prompt"])
        self.assertTrue(proc.terminated)

    def test_complete_reads_result_text_when_no_chunks_arrive(self):
        proc = _FakeProc([_ok(1, {}), _ok(2, {"sessionId": "s-1"}), _ok(3, {"text": "plain answer"})])
        result, _popen = self._complete(proc)
        self.assertEqual(result, "plain answer")

    def test_complete_passes_model_via_acp(self):
        proc = _FakeProc([
            _ok(1, {}),
            _ok(2, {"sessionId": "s-1", "models": {"currentModelId": "default", "availableModels": [{"modelId": "gemini-x", "name": "Gemini X"}]}}),
            _ok(3, {}),
            json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": '{"clips": []}'}}}}),
            _ok(4, {"stopReason": "end_turn"}),
        ])
        self._complete(proc, model="gemini-x")
        cmd = acp._stdio_command("/fake/agy", "default", "gemini-x")
        self.assertNotIn("--model", cmd)
        reqs = _requests(proc)
        self.assertEqual([m["method"] for m in reqs], ["initialize", "session/new", "session/set_model", "session/prompt"])
        self.assertEqual(reqs[2]["params"], {"sessionId": "s-1", "modelId": "gemini-x"})

    def test_complete_captures_usage_into_usage_out(self):
        proc = _FakeProc([
            _ok(1, {}),
            _ok(2, {"sessionId": "s-1", "models": {"currentModelId": "default", "availableModels": [{"modelId": "gemini-x", "name": "Gemini X"}]}}),
            _ok(3, {}),
            json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "OK"}}}}),
            _ok(4, {
                "stopReason": "end_turn",
                "usage": {
                    "inputTokens": 11550,
                    "outputTokens": 12,
                    "cachedReadTokens": 100,
                    "cachedWriteTokens": 0,
                    "thoughtTokens": 10,
                    "totalTokens": 11562,
                },
            }),
        ])
        usage_out = {}
        result, _popen = self._complete(proc, model="gemini-x", usage_out=usage_out)
        self.assertEqual(result, "OK")
        self.assertEqual(usage_out, {
            "input_tokens": 11550,
            "output_tokens": 12,
            "cached_read_tokens": 100,
            "cached_write_tokens": 0,
            "thoughts_tokens": 10,
            "total_tokens": 11562,
            "model_used": "gemini-x",
            "finish_reason": "end_turn",
        })

    def test_complete_sends_cancel_before_start(self):
        cancel = threading.Event()
        cancel.set()
        with patch.object(acp.subprocess, "Popen") as popen:
            with self.assertRaises(RuntimeError) as ctx:
                acp.complete("hi", cancel_event=cancel, binary="/fake/agy")
        self.assertEqual(str(ctx.exception), "CANCELLED_BY_USER")
        popen.assert_not_called()

    def test_complete_cancel_mid_flight_terminates_child(self):
        proc = _FakeProc([])
        cancel = threading.Event()

        proc.stdout.sleep_on_empty = 0.3
        client, deadline = self._client(proc, cancel_event=cancel)
        threading.Timer(0.15, cancel.set).start()
        try:
            req_id = client.request("initialize", {}, deadline)
            with self.assertRaises(RuntimeError) as ctx:
                client.wait(req_id, deadline)
        finally:
            client.close()
        self.assertEqual(str(ctx.exception), "CANCELLED_BY_USER")
        self.assertTrue(proc.terminated)

    def test_complete_maps_rpc_error_to_provider_error(self):
        proc = _FakeProc([_ok(1, {}), _err(2, "denied")])
        with self.assertRaises(acp.AntigravityError) as ctx:
            self._complete(proc)
        self.assertIn("ACP error", str(ctx.exception))
        self.assertTrue(proc.terminated)

    def test_complete_timeout_uses_configured_timeout(self):
        proc = _FakeProc([])
        start = __import__("time").monotonic()
        proc.stdout.sleep_on_empty = 0.4
        client, deadline = self._client(proc, timeout_s=0.3)
        try:
            req_id = client.request("initialize", {}, deadline)
            with self.assertRaises(acp.AntigravityError) as ctx:
                client.wait(req_id, deadline)
        finally:
            client.close()
        self.assertIn("timed out", str(ctx.exception))
        self.assertLess(__import__("time").monotonic() - start, 5.0)
        self.assertTrue(proc.terminated)

    def test_complete_missing_session_id_is_error(self):
        proc = _FakeProc([_ok(1, {}), _ok(2, {})])
        with self.assertRaises(acp.AntigravityError):
            self._complete(proc)

    def test_handshake_runs_initialize_and_session_new_only(self):
        proc = _FakeProc([_ok(1, {"protocolVersion": 1}), _ok(2, {"sessionId": "s-1"})])
        with patch.object(acp.subprocess, "Popen", return_value=proc):
            res = acp.handshake("default", binary="/fake/agy")
        self.assertTrue(res["ok"])
        self.assertEqual([m["method"] for m in _requests(proc)], ["initialize", "session/new"])
        self.assertTrue(proc.terminated)

    def test_handshake_error_is_provider_error(self):
        proc = _FakeProc([_ok(1, {}), _err(2, "denied")])
        with patch.object(acp.subprocess, "Popen", return_value=proc):
            with self.assertRaises(acp.AntigravityError):
                acp.handshake("default", binary="/fake/agy")

    def test_missing_binary_is_reported(self):
        with patch.object(acp, "resolve_binary", return_value=None):
            with self.assertRaises(acp.AntigravityError):
                acp.complete("hi")
            with self.assertRaises(acp.AntigravityError):
                acp.handshake("default")
            with self.assertRaises(acp.AntigravityError):
                acp.start_login("default", binary="/fake/agy")

    def test_child_exit_before_reply_is_reported(self):
        proc = _FakeProc([])
        proc.returncode = 1
        with self.assertRaises(acp.AntigravityError) as ctx:
            self._complete(proc)
        self.assertIn("exited before replying", str(ctx.exception))


class TestLogin(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp
        env = patch.dict(os.environ, {"ANTIGRAVITY_DATA_DIR": tmp.name, "ANTIGRAVITY_BIN": "/fake/agy", "ANTIGRAVITY_TIMEOUT_S": "5"})
        env.start()
        self.addCleanup(env.stop)

    def test_start_login_runs_official_login_and_returns_url(self):
        proc = _LoginProc()
        with patch.object(acp.subprocess, "Popen", return_value=proc) as popen:
            res = acp.start_login("work", binary="/fake/agy")
        try:
            self.assertTrue(res["ok"])
            self.assertTrue(res["needs_code"])
            self.assertEqual(res["auth_url"], "https://accounts.google.com/o/oauth2/auth?state=1")
            cmd = popen.call_args[0][0]
            self.assertEqual(cmd, ["/fake/agy", "login", "--no-browser"])
            env = popen.call_args[1]["env"]
            self.assertTrue(os.path.isabs(env["ANTIGRAVITY_GEMINI_DIR"]))
            self.assertIn("work", env["ANTIGRAVITY_GEMINI_DIR"])
            self.assertTrue(os.path.isabs(env["ANTIGRAVITY_APP_DATA_DIR"]))
            self.assertIn("work", env["ANTIGRAVITY_APP_DATA_DIR"])
            self.assertIn("work", popen.call_args[1]["cwd"])
            self.assertIsNotNone(popen.call_args[1]["stdin"])
        finally:
            acp._close_session("work", acp._LOGIN_SESSIONS["work"])

    def test_start_login_reads_url_without_newline_or_with_ansi_and_chunks(self):
        proc = _LoginProc(lines="")
        proc.stdout = _LiveStdout([
            b"Open this link in a browser to log in with Google:\n\n  \x1b[32m",
            b"https://accounts.google.com/o/oauth2/auth?state=ansi\x1b[0m",
        ])
        with patch.object(acp.subprocess, "Popen", return_value=proc):
            res = acp.start_login("default", binary="/fake/agy")
            try:
                self.assertTrue(res["ok"])
                self.assertTrue(res["needs_code"])
                self.assertEqual(
                    res["auth_url"],
                    "https://accounts.google.com/o/oauth2/auth?state=ansi",
                )
            finally:
                session = acp._LOGIN_SESSIONS.get("default")
                if session:
                    acp._close_session("default", session)

    def test_complete_login_sends_code_and_returns_ok(self):
        proc = _LoginProc()
        with patch.object(acp.subprocess, "Popen", return_value=proc):
            acp.start_login("default", binary="/fake/agy")
        res = acp.complete_login("default", "https://antigravity.google/oauth-callback?code=abc")
        self.assertTrue(res["ok"])
        self.assertIn(b"oauth-callback?code=abc\n", bytes(proc.stdin.buffer))
        self.assertNotIn("default", acp._LOGIN_SESSIONS)

    def test_login_failure_returns_error(self):
        proc = _LoginProc(exit_code=1)
        with patch.object(acp.subprocess, "Popen", return_value=proc):
            acp.start_login("default", binary="/fake/agy")
        with self.assertRaises(acp.AntigravityError) as ctx:
            acp.complete_login("default", "code-123")
        self.assertIn("exited with code 1", str(ctx.exception))

    def test_start_login_failure_before_url_returns_error(self):
        proc = _LoginProc(lines="boom\n")
        proc.returncode = 1
        with patch.object(acp.subprocess, "Popen", return_value=proc):
            with self.assertRaises(acp.AntigravityError) as ctx:
                acp.start_login("default", binary="/fake/agy")
        self.assertIn("exited with code 1", str(ctx.exception))

    def test_login_is_locked_per_profile(self):
        proc = _LoginProc()
        with patch.object(acp.subprocess, "Popen", return_value=proc) as popen:
            acp.start_login("work", binary="/fake/agy")
            try:
                with self.assertRaises(acp.AntigravityError) as ctx:
                    acp.start_login("work", binary="/fake/agy")
                self.assertIn("already running", str(ctx.exception))
                self.assertEqual(popen.call_count, 1)
            finally:
                acp._close_session("work", acp._LOGIN_SESSIONS["work"])

    def test_complete_login_requires_a_single_line_code(self):
        with self.assertRaises(ValueError):
            acp.complete_login("default", "   ")
        with self.assertRaises(ValueError):
            acp.complete_login("default", "line1\nline2")

    def test_complete_login_without_session_is_reported(self):
        with self.assertRaises(acp.AntigravityError) as ctx:
            acp.complete_login("default", "code-123")
        self.assertIn("No login is in progress", str(ctx.exception))

    def test_login_timeout_terminates_child(self):
        class _Hanging(_LoginProc):
            def wait(self, timeout=None):
                raise subprocess.TimeoutExpired("antigravity-login", timeout or 0)

        proc = _Hanging()
        with patch.object(acp.subprocess, "Popen", return_value=proc), patch(
            "luna.clipper.antigravity_acp._terminate_tree"
        ) as terminate:
            acp.start_login("default", binary="/fake/agy")
            with self.assertRaises(acp.AntigravityError) as ctx:
                acp.complete_login("default", "code-123")
        self.assertIn("timed out", str(ctx.exception))
        self.assertGreaterEqual(terminate.call_count, 1)

    def test_status_shape_and_missing_binary_message(self):
        with patch.dict(os.environ, {
            "GEMINI_API_KEY": "", "GOOGLE_API_KEY": "", "GOOGLE_APPLICATION_CREDENTIALS": "",
        }):
            with patch.object(acp, "resolve_binary", return_value="/bin/agy"):
                status = acp.get_status("default")
            self.assertEqual(set(status), {
                "binary_found", "binary_path", "active_profile", "profiles", "authenticated_hint", "error", "install_supported", "install_running",
            })
            self.assertTrue(status["binary_found"])
            self.assertIsNone(status["error"])
            self.assertFalse(status["authenticated_hint"])
            with patch.object(acp, "resolve_binary", return_value=None):
                status = acp.get_status("default")
            self.assertFalse(status["binary_found"])
            self.assertIn("not found", status["error"])

    def test_status_hint_counts_environment_api_key(self):
        with patch.dict(os.environ, {
            "GEMINI_API_KEY": "fake-key", "GOOGLE_API_KEY": "", "GOOGLE_APPLICATION_CREDENTIALS": "",
        }):
            with patch.object(acp, "resolve_binary", return_value="/bin/agy"):
                status = acp.get_status("default")
        self.assertTrue(status["authenticated_hint"])

    def test_profile_hint_never_reads_file_contents(self):
        acp.ensure_profile("work")
        with open(os.path.join(acp.profile_dirs("work")["gemini_dir"], "session.bin"), "wb") as fh:
            fh.write(b"SECRET-TOKEN")
        with patch("builtins.open", side_effect=AssertionError("must not open session files")):
            self.assertTrue(acp.profile_looks_authenticated("work"))


class TestRoutes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {
            "ANTIGRAVITY_DATA_DIR": tmp.name,
            "ANTIGRAVITY_BIN": "/fake/agy",
            "ANTIGRAVITY_PROFILE": "default",
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ["LUNA_ALLOWED_HOSTS"] = "testserver,localhost,127.0.0.1,[::1]"
        self.client = TestClient(app)

    def test_status_route(self):
        with patch.object(acp, "resolve_binary", return_value="/fake/agy"):
            res = self.client.get("/api/antigravity/status")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(set(res.json()), {
            "binary_found", "binary_path", "active_profile", "profiles", "authenticated_hint", "error", "install_supported", "install_running",
        })

    def test_login_route_returns_auth_url_and_conflict(self):
        started = {
            "ok": True,
            "profile": "default",
            "auth_url": "https://accounts.google.com/o/oauth2/auth?state=1",
            "needs_code": True,
            "message": "ok",
        }
        with patch.object(acp, "start_login", return_value=started):
            res = self.client.post("/api/antigravity/login", json={"profile": "default"})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["ok"])
        self.assertEqual(res.json()["auth_url"], started["auth_url"])

        with patch.object(acp, "start_login", side_effect=acp.AntigravityError("A login is already running for profile 'default'.")):
            res = self.client.post("/api/antigravity/login", json={"profile": "default"})
        self.assertEqual(res.status_code, 409)

    def test_login_complete_route(self):
        with patch.object(acp, "complete_login", return_value={"ok": True, "profile": "default", "message": "ok"}) as complete:
            res = self.client.post("/api/antigravity/login/complete", json={"profile": "default", "code": "code-123"})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["ok"])
        complete.assert_called_once_with("default", "code-123")

        with patch.object(acp, "complete_login", side_effect=ValueError("code required")):
            res = self.client.post("/api/antigravity/login/complete", json={"profile": "default", "code": ""})
        self.assertEqual(res.status_code, 400)

        with patch.object(acp, "complete_login", side_effect=acp.AntigravityError("No login is in progress for profile 'default'.")):
            res = self.client.post("/api/antigravity/login/complete", json={"profile": "default", "code": "x"})
        self.assertEqual(res.status_code, 409)

    def test_login_route_maps_generic_error_to_500(self):
        with patch.object(acp, "start_login", side_effect=acp.AntigravityError("no binary")):
            res = self.client.post("/api/antigravity/login", json={"profile": "default"})
        self.assertEqual(res.status_code, 500)
        self.assertIn("no binary", res.json()["detail"])

    def test_login_route_rejects_bad_profile(self):
        res = self.client.post("/api/antigravity/login", json={"profile": "../evil"})
        self.assertEqual(res.status_code, 400)

    def test_test_route(self):
        with patch.object(acp, "handshake", return_value={"ok": True, "profile": "default", "message": "ready"}):
            res = self.client.post("/api/antigravity/test", json={"profile": "default", "model": ""})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["ok"])

    def test_test_route_maps_provider_error(self):
        with patch.object(acp, "handshake", side_effect=acp.AntigravityError("no binary")):
            res = self.client.post("/api/antigravity/test", json={})
        self.assertEqual(res.status_code, 500)
        self.assertIn("no binary", res.json()["detail"])

    def test_profiles_route_creates_folder(self):
        res = self.client.post("/api/antigravity/profiles", json={"profile": "studio_1"})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["profile"], "studio_1")
        self.assertIn("studio_1", data["profiles"])
        self.assertTrue(os.path.isdir(acp.profile_dirs("studio_1")["gemini_dir"]))

    def test_profiles_route_rejects_path_traversal(self):
        res = self.client.post("/api/antigravity/profiles", json={"profile": "../../etc"})
        self.assertEqual(res.status_code, 400)


class TestSettingsAndPreflight(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env_path = os.path.join(tmp.name, ".env")
        base_dir = patch("luna.app.BASE_DIR", tmp.name)
        base_dir.start()
        self.addCleanup(base_dir.stop)
        environ = patch.dict(os.environ, {
            "ANTIGRAVITY_DATA_DIR": os.path.join(tmp.name, "ag"),
            "ANTIGRAVITY_PROFILE": "default",
            "ANTIGRAVITY_TIMEOUT_S": "120",
        })
        environ.start()
        self.addCleanup(environ.stop)
        os.environ["LUNA_ALLOWED_HOSTS"] = "testserver,localhost,127.0.0.1,[::1]"
        self.client = TestClient(app)

    def test_settings_accept_antigravity_provider_and_fields(self):
        with patch.object(app_module, "free_fast_mode", return_value=False):
            res = self.client.post("/api/settings", json={
                "llm_provider": "antigravity",
                "antigravity_bin": "/opt/agy",
                "antigravity_model": "agy-model",
                "antigravity_profile": "work",
                "antigravity_timeout_s": 90,
            })
        self.assertEqual(res.status_code, 200)
        with open(self.env_path, encoding="utf-8") as f:
            content = f.read()
        self.assertIn("LLM_PROVIDER=antigravity", content)
        self.assertIn("ANTIGRAVITY_BIN=/opt/agy", content)
        self.assertIn("ANTIGRAVITY_MODEL=agy-model", content)
        self.assertIn("ANTIGRAVITY_PROFILE=work", content)
        self.assertIn("ANTIGRAVITY_TIMEOUT_S=90", content)

        with patch.object(acp, "resolve_binary", return_value="/opt/agy"):
            got = self.client.get("/api/settings").json()
        self.assertEqual(got["llm_provider"], "antigravity")
        self.assertEqual(got["antigravity_profile"], "work")
        self.assertEqual(got["antigravity_timeout_s"], 90)
        self.assertTrue(got["antigravity_ready"])

    def test_settings_get_reports_antigravity_not_ready(self):
        with patch.object(acp, "resolve_binary", return_value=None):
            got = self.client.get("/api/settings").json()
        self.assertFalse(got["antigravity_ready"])
        self.assertEqual(got["antigravity_profile"], "default")
        self.assertEqual(got["antigravity_timeout_s"], 120)

    def test_settings_reject_bad_profile_and_timeout(self):
        res = self.client.post("/api/settings", json={"llm_provider": "antigravity", "antigravity_profile": "../x"})
        self.assertEqual(res.status_code, 400)
        res = self.client.post("/api/settings", json={"antigravity_timeout_s": 1})
        self.assertEqual(res.status_code, 422)

    def test_preflight_does_not_require_gemini_or_openai_key(self):
        with patch.dict(os.environ, {
            "FREE_FAST_MODE": "0",
            "LLM_PROVIDER": "antigravity",
            "GEMINI_API_KEY": "",
            "OPENAI_API_KEY": "",
            "LOCAL_TRANSCRIBE_PROVIDER": "youtube",
        }), patch.object(acp, "is_available", return_value=True):
            self.assertIsNone(_missing_ai_clip_api_keys())

    def test_preflight_blocks_when_antigravity_binary_missing(self):
        with patch.dict(os.environ, {
            "FREE_FAST_MODE": "0",
            "LLM_PROVIDER": "antigravity",
            "LOCAL_TRANSCRIBE_PROVIDER": "youtube",
        }), patch.object(acp, "is_available", return_value=False):
            msg = _missing_ai_clip_api_keys()
        self.assertIn("Antigravity", msg)

    def test_process_preflight_returns_400_when_binary_missing(self):
        with patch.dict(os.environ, {
            "FREE_FAST_MODE": "0",
            "LLM_PROVIDER": "antigravity",
            "LOCAL_TRANSCRIBE_PROVIDER": "youtube",
            "GEMINI_API_KEY": "",
            "OPENAI_API_KEY": "",
        }), patch.object(acp, "is_available", return_value=False):
            res = self.client.post("/api/process", json={
                "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "action": "type_yt_ai_clip",
            })
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.headers.get("X-Luna-Error-Code"), "MISSING_API_KEYS")


class TestLlmHooks(unittest.TestCase):
    def test_call_llm_routes_antigravity_provider(self):
        with patch.object(llm, "llm_provider", return_value="antigravity"), patch(
            "luna.clipper.antigravity_acp.complete", return_value='{"clips": []}'
        ) as complete, patch.dict(
            os.environ, {"ANTIGRAVITY_MODEL": "", "ANTIGRAVITY_TIMEOUT_S": ""}
        ):
            self.assertEqual(llm.call_llm("prompt"), '{"clips": []}')
        complete.assert_called_once()
        self.assertEqual(complete.call_args[0][0], "prompt")
        self.assertIsNone(complete.call_args.kwargs.get("model"))
        self.assertEqual(complete.call_args.kwargs.get("timeout_s"), 120)

    def test_call_llm_forwards_antigravity_model_and_scaled_timeout(self):
        large_prompt = "x" * 75_000
        with patch.object(llm, "llm_provider", return_value="antigravity"), patch(
            "luna.clipper.antigravity_acp.complete", return_value='{"clips": []}'
        ) as complete, patch.dict(
            os.environ, {"ANTIGRAVITY_MODEL": "gemini-helium-high", "ANTIGRAVITY_TIMEOUT_S": "120"}
        ):
            self.assertEqual(llm.call_llm(large_prompt), '{"clips": []}')
        complete.assert_called_once()
        self.assertEqual(complete.call_args.kwargs.get("model"), "gemini-helium-high")
        self.assertEqual(complete.call_args.kwargs.get("timeout_s"), 300)

        with patch.object(llm, "llm_provider", return_value="antigravity"), patch(
            "luna.clipper.antigravity_acp.complete", return_value='{"clips": []}'
        ) as complete, patch.dict(
            os.environ, {"ANTIGRAVITY_MODEL": "gemini-helium-high", "ANTIGRAVITY_TIMEOUT_S": "420"}
        ):
            self.assertEqual(llm.call_llm(large_prompt), '{"clips": []}')
        self.assertEqual(complete.call_args.kwargs.get("timeout_s"), 420)

    def test_call_llm_records_antigravity_usage_meta(self):
        def _fake_complete(_prompt, **kwargs):
            kwargs["usage_out"].update({
                "input_tokens": 500,
                "output_tokens": 120,
                "thoughts_tokens": 40,
                "total_tokens": 620,
                "model_used": "gemini-helium-high",
                "finish_reason": "end_turn",
            })
            return '{"clips": []}'

        llm.reset_last_llm_meta()
        with patch.object(llm, "llm_provider", return_value="antigravity"), patch(
            "luna.clipper.antigravity_acp.complete", side_effect=_fake_complete
        ), patch.dict(os.environ, {"ANTIGRAVITY_MODEL": "gemini-helium-high", "ANTIGRAVITY_TIMEOUT_S": "120"}):
            self.assertEqual(llm.call_llm("prompt"), '{"clips": []}')
        meta = llm.get_last_llm_meta()
        self.assertEqual(meta["input_tokens"], 500)
        self.assertEqual(meta["output_tokens"], 120)
        self.assertEqual(meta["thoughts_tokens"], 40)
        self.assertEqual(meta["total_tokens"], 620)
        self.assertEqual(meta["model_used"], "gemini-helium-high")

    def test_get_highlights_aggregates_token_usage(self):
        segments = [{"start": 0.0, "end": 25.0, "text": "hello world"}]

        def _fake_llm(_prompt):
            return '{"clips": [{"first": 0, "last": 0, "score": 90, "title": "Hook", "standalone": true, "story_complete": true}]}'

        _fake_llm.get_last_call_meta = lambda: {
            "input_tokens": 1000,
            "output_tokens": 200,
            "thoughts_tokens": 50,
            "total_tokens": 1200,
            "model_used": "gemini-helium-high",
        }
        res = highlights.get_highlights(
            {"segments": segments, "duration": 25.0},
            num_clips=1,
            llm_fn=_fake_llm,
            polish_boundaries=False,
        )
        tu = res.get("token_usage")
        self.assertIsNotNone(tu)
        self.assertEqual(tu["calls"], 1)
        self.assertEqual(tu["input_tokens"], 1000)
        self.assertEqual(tu["output_tokens"], 200)
        self.assertEqual(tu["thoughts_tokens"], 50)
        self.assertEqual(tu["total_tokens"], 1200)
        self.assertEqual(tu["model_used"], "gemini-helium-high")

    def test_highlights_credentials_check_uses_binary_not_api_key(self):
        with patch.object(highlights, "llm_provider", return_value="antigravity"), patch(
            "luna.clipper.antigravity_acp.is_available", return_value=True
        ):
            self.assertTrue(highlights._has_llm_credentials())
        with patch.object(highlights, "llm_provider", return_value="antigravity"), patch(
            "luna.clipper.antigravity_acp.is_available", return_value=False
        ):
            self.assertFalse(highlights._has_llm_credentials())

    def test_existing_providers_still_work(self):
        with patch.object(llm, "call_openai_llm", return_value="o") as openai_mock:
            with patch.object(llm, "llm_provider", return_value="openai"):
                self.assertEqual(llm.call_llm("p"), "o")
        openai_mock.assert_called_once()
        with patch.object(llm, "call_gemini_llm", return_value="g") as gemini_mock:
            with patch.object(llm, "llm_provider", return_value="gemini"):
                self.assertEqual(llm.call_llm("p"), "g")
        gemini_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
