# SPDX-License-Identifier: MIT
# This file is part of Luna's clip pipeline. See luna/clipper/LICENSE and
# THIRD_PARTY_NOTICES.md for the upstream notice.

"""Antigravity ACP provider: official CLI login, isolated session profiles and JSON-RPC stdio client.

ACP (Agent Client Protocol) speaks JSON-RPC 2.0 over stdin/stdout. Every call
starts one child process, so a cancel or timeout can always tear it down cleanly.
"""
import json
import os
import re
import selectors
import shutil
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional

from .config import (
    antigravity_bin,
    antigravity_data_root,
    antigravity_profile,
    antigravity_timeout_s,
)

_PROFILE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_DEFAULT_PROFILE = "default"
_BINARY_NAMES = ("agy", "antigravity")
_LOGIN_LOCK = threading.Lock()
_ACTIVE_LOGINS: set = set()


class AntigravityError(RuntimeError):
    """User-facing Antigravity ACP failure with a safe, secret-free message."""


def normalize_profile(value: Optional[str]) -> str:
    """Return a validated profile name or raise ValueError."""
    cleaned = str(value or "").strip()
    if not cleaned:
        return _DEFAULT_PROFILE
    if not _PROFILE_RE.fullmatch(cleaned):
        raise ValueError("Profile must match [a-z0-9_-]{1,32}")
    return cleaned


def resolve_binary(explicit: Optional[str] = None) -> Optional[str]:
    """Find the official Antigravity binary: explicit path, then agy, then antigravity on PATH."""
    configured = (explicit or "").strip() or antigravity_bin()
    if configured:
        expanded = os.path.expanduser(configured)
        if os.path.sep in expanded or (os.altsep and os.altsep in expanded):
            return expanded if os.path.isfile(expanded) and os.access(expanded, os.X_OK) else None
        return shutil.which(expanded)
    for name in _BINARY_NAMES:
        found = shutil.which(name)
        if found:
            return found
    return None


def profiles_root() -> str:
    return os.path.join(antigravity_data_root(), "profiles")


def profile_dirs(profile: Optional[str] = None) -> Dict[str, str]:
    """Isolated session folders for one profile (gemini dir and app data dir)."""
    name = normalize_profile(profile)
    base = os.path.join(profiles_root(), name)
    return {"gemini_dir": os.path.join(base, "gemini"), "app_data_dir": os.path.join(base, "app-data")}


def list_profiles() -> List[str]:
    """Known profile names, always including 'default' first."""
    root = profiles_root()
    names = []
    if os.path.isdir(root):
        try:
            names = [
                entry
                for entry in os.listdir(root)
                if _PROFILE_RE.fullmatch(entry) and os.path.isdir(os.path.join(root, entry))
            ]
        except OSError:
            names = []
    names = sorted(set(names))
    if _DEFAULT_PROFILE in names:
        names.remove(_DEFAULT_PROFILE)
        names.insert(0, _DEFAULT_PROFILE)
    elif _DEFAULT_PROFILE not in names:
        names.insert(0, _DEFAULT_PROFILE)
    return names


def ensure_profile(profile: Optional[str]) -> str:
    """Create the profile's isolated folders if missing and return the normalized name."""
    name = normalize_profile(profile)
    dirs = profile_dirs(name)
    os.makedirs(dirs["gemini_dir"], exist_ok=True)
    os.makedirs(dirs["app_data_dir"], exist_ok=True)
    return name


def _profile_has_files(profile: str) -> bool:
    dirs = profile_dirs(profile)
    for folder in dirs.values():
        if not os.path.isdir(folder):
            continue
        try:
            with os.scandir(folder) as entries:
                if any(True for _ in entries):
                    return True
        except OSError:
            continue
    return False


def profile_looks_authenticated(profile: Optional[str] = None) -> bool:
    """Best-effort hint only: the profile folder has non-empty session files.

    Never reads, parses, copies or logs any token content.
    """
    name = normalize_profile(profile)
    if name != _DEFAULT_PROFILE or name in list_profiles():
        return _profile_has_files(name)
    return False


def get_status(profile: Optional[str] = None) -> Dict[str, Any]:
    """Report binary presence, profile list and a secret-free login hint."""
    active = normalize_profile(profile) if profile else antigravity_profile()
    binary = resolve_binary()
    profiles = list_profiles()
    if active not in profiles:
        profiles.insert(0, active)
    return {
        "binary_found": bool(binary),
        "binary_path": binary,
        "active_profile": active,
        "profiles": profiles,
        "authenticated_hint": profile_looks_authenticated(active),
        "error": None if binary else "Antigravity CLI not found. Install it or set ANTIGRAVITY_BIN.",
    }


def _relative_dir_args(dirs: Dict[str, str]) -> List[str]:
    """CLI requires relative --gemini-dir/--app-data-dir, so run it with the profile folder as cwd."""
    return [
        "--gemini-dir=gemini",
        "--app-data-dir=app-data",
    ]


def _profile_cwd(profile: str) -> str:
    return os.path.dirname(profile_dirs(profile)["gemini_dir"])


def _login_command(binary: str, profile: str) -> List[str]:
    return [binary, "acp", "--login", *_relative_dir_args(profile_dirs(profile))]


def _terminate_tree(proc: subprocess.Popen, grace_s: float = 2.0) -> None:
    """Stop a child process and its descendants (Windows uses taskkill /T)."""
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
                timeout=max(2.0, grace_s),
            )
        else:
            proc.terminate()
            try:
                proc.wait(timeout=grace_s)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=grace_s)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def run_login(
    profile: Optional[str] = None,
    timeout_s: Optional[float] = None,
    binary: Optional[str] = None,
) -> Dict[str, Any]:
    """Run the official `antigravity acp --login` for one profile, serialized per profile.

    The child inherits stdout/stderr so the browser login can be completed; we never
    read or copy OAuth tokens.
    """
    name = normalize_profile(profile)
    binary = binary or resolve_binary()
    if not binary:
        raise AntigravityError("Antigravity CLI not found. Install it or set ANTIGRAVITY_BIN.")
    ensure_profile(name)
    with _LOGIN_LOCK:
        if name in _ACTIVE_LOGINS:
            raise AntigravityError(f"A login is already running for profile '{name}'.")
        _ACTIVE_LOGINS.add(name)

    proc: Optional[subprocess.Popen] = None
    try:
        proc = subprocess.Popen(
            _login_command(binary, name),
            stdin=subprocess.DEVNULL,
            stdout=None,
            stderr=None,
            cwd=_profile_cwd(name),
        )
        deadline = time.monotonic() + float(timeout_s or antigravity_timeout_s())
        while proc.poll() is None:
            if time.monotonic() >= deadline:
                _terminate_tree(proc)
                raise AntigravityError(
                    f"Login timed out after {int(float(timeout_s or antigravity_timeout_s()))}s. "
                    "Complete the Google sign-in in the browser and try again."
                )
            time.sleep(0.1)
        if proc.returncode != 0:
            raise AntigravityError(
                f"Antigravity login exited with code {proc.returncode}. "
                "Finish the Google sign-in in the browser and try again."
            )
        return {"ok": True, "profile": name, "message": f"Logged in profile '{name}'."}
    except FileNotFoundError as exc:
        raise AntigravityError(f"Antigravity CLI not found: {binary}") from exc
    finally:
        if proc is not None and proc.poll() is None:
            _terminate_tree(proc)
        with _LOGIN_LOCK:
            _ACTIVE_LOGINS.discard(name)


def _stdio_command(binary: str, profile: str, model: str = "") -> List[str]:
    cmd = [binary, "acp", "--stdio", *_relative_dir_args(profile_dirs(profile))]
    if model.strip():
        cmd.extend(["--model", model.strip()])
    return cmd


class _AcpClient:
    """One-shot JSON-RPC 2.0 client over a child process's stdio pipes."""

    def __init__(self, proc: subprocess.Popen, cancel_event: Optional[threading.Event] = None):
        self.proc = proc
        self.cancel_event = cancel_event
        self.next_id = 0
        self.read_buf = bytearray()
        self.selector = None
        self.use_selector = False
        if proc.stdout is not None:
            try:
                self.selector = selectors.DefaultSelector()
                self.selector.register(proc.stdout, selectors.EVENT_READ)
                self.use_selector = True
            except (OSError, ValueError):
                self.selector = None
                self.use_selector = False

    def close(self) -> None:
        if self.selector is not None:
            try:
                self.selector.close()
            except Exception:
                pass
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        _terminate_tree(self.proc)

    def _send(self, message: Dict[str, Any]) -> None:
        if self.proc.stdin is None:
            raise AntigravityError("ACP session has no stdin pipe.")
        self.proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def request(self, method: str, params: Dict[str, Any], deadline: float) -> int:
        self.next_id += 1
        self._send({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params})
        return self.next_id

    def notify(self, method: str, params: Dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def wait(self, target_id: int, deadline: float, chunks: Optional[List[str]] = None) -> Dict[str, Any]:
        while True:
            message = self._read_message(deadline)
            if message.get("id") == target_id and ("result" in message or "error" in message):
                if message.get("error"):
                    raise AntigravityError(f"ACP error: {message['error']}")
                return message
            method = message.get("method")
            if method == "session/update" and chunks is not None:
                text = _extract_chunk_text(message)
                if text:
                    chunks.append(text)
            elif method == "session/request_permission" and "id" in message:
                self._send({
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "error": {"code": -32000, "message": "Permission requests are disabled in Luna."},
                })
                raise AntigravityError("Antigravity requested interactive permission, which Luna does not allow.")

    def _read_message(self, deadline: float) -> Dict[str, Any]:
        if self.proc.stdout is None:
            raise AntigravityError("ACP session has no stdout pipe.")
        while True:
            nl = self.read_buf.find(b"\n")
            if nl != -1:
                raw = bytes(self.read_buf[:nl]).decode("utf-8", errors="replace").strip()
                del self.read_buf[: nl + 1]
                if not raw:
                    continue
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise AntigravityError("ACP sent invalid JSON output.") from exc
                if not isinstance(parsed, dict):
                    raise AntigravityError("ACP message must be a JSON object.")
                return parsed

            if self.cancel_event is not None and self.cancel_event.is_set():
                raise RuntimeError("CANCELLED_BY_USER")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AntigravityError("Antigravity ACP timed out.")
            read1 = getattr(self.proc.stdout, "read1", None)
            if not self.use_selector:
                time.sleep(min(0.02, remaining))
                if self.cancel_event is not None and self.cancel_event.is_set():
                    raise RuntimeError("CANCELLED_BY_USER")
                chunk = read1(4096) if callable(read1) else self.proc.stdout.read(4096)
            else:
                if not self.selector.select(timeout=min(0.2, remaining)):
                    continue
                chunk = read1(4096) if callable(read1) else self.proc.stdout.read(4096)
            if not chunk:
                if self.cancel_event is not None and self.cancel_event.is_set():
                    raise RuntimeError("CANCELLED_BY_USER")
                if time.monotonic() >= deadline:
                    raise AntigravityError("Antigravity ACP timed out.")
                stderr_text = ""
                if self.proc.stderr is not None:
                    try:
                        stderr_text = self.proc.stderr.read().decode("utf-8", errors="replace").strip()
                    except Exception:
                        stderr_text = ""
                detail = stderr_text[:200] or self.proc.poll()
                raise AntigravityError(
                    f"Antigravity ACP exited before replying: {detail if detail is not None else 'EOF'}"
                )
            self.read_buf.extend(chunk)


def _extract_chunk_text(message: Dict[str, Any]) -> str:
    update = (message.get("params") or {}).get("update") or {}
    kind = update.get("sessionUpdate") or update.get("type")
    if kind != "agent_message_chunk":
        return ""
    if isinstance(update.get("text"), str):
        return update["text"]
    content = update.get("content")
    if isinstance(content, dict) and isinstance(content.get("text"), str):
        return content["text"]
    if isinstance(content, str):
        return content
    return ""


def _start_client(
    profile: Optional[str],
    model: str,
    cancel_event: Optional[threading.Event],
    timeout_s: Optional[float],
    binary: Optional[str] = None,
) -> tuple:
    name = normalize_profile(profile)
    binary = binary or resolve_binary()
    if not binary:
        raise AntigravityError("Antigravity CLI not found. Install it or set ANTIGRAVITY_BIN.")
    ensure_profile(name)
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("CANCELLED_BY_USER")
    cmd = _stdio_command(binary, name, model or "")
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
        cwd=_profile_cwd(name),
    )
    client = _AcpClient(proc, cancel_event=cancel_event)
    deadline = time.monotonic() + float(timeout_s or antigravity_timeout_s())
    return client, name, deadline


def handshake(
    profile: Optional[str] = None,
    model: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
    timeout_s: Optional[float] = None,
    binary: Optional[str] = None,
) -> Dict[str, Any]:
    """Light ACP test: initialize plus session/new, then stop the child process."""
    client, name, deadline = _start_client(
        profile or antigravity_profile(), model or "", cancel_event, timeout_s, binary=binary
    )
    try:
        init_id = client.request(
            "initialize",
            {"protocolVersion": 1, "capabilities": {}, "clientInfo": {"name": "luna", "version": "3.2.0"}},
            deadline,
        )
        client.wait(init_id, deadline)
        new_id = client.request(
            "session/new",
            {"cwd": os.getcwd(), "mcpServers": []},
            deadline,
        )
        result = client.wait(new_id, deadline).get("result") or {}
        if not result.get("sessionId"):
            raise AntigravityError("ACP session/new did not return a sessionId.")
        return {"ok": True, "profile": name, "message": f"Connected to Antigravity ACP on profile '{name}'."}
    except (AntigravityError, RuntimeError):
        raise
    except Exception as exc:
        raise AntigravityError(f"Antigravity ACP handshake failed: {exc}") from exc
    finally:
        client.close()


def _extract_text(messages_response: Optional[Dict[str, Any]], chunk_text: str) -> str:
    text = chunk_text.strip()
    if text:
        return text
    result_obj = (messages_response or {}).get("result") or {}
    for key in ("text", "response", "output"):
        value = result_obj.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def complete(
    prompt: str,
    cancel_event: Optional[threading.Event] = None,
    profile: Optional[str] = None,
    model: Optional[str] = None,
    timeout_s: Optional[float] = None,
    binary: Optional[str] = None,
) -> str:
    """Send one prompt to `antigravity acp --stdio` and return the agent's text reply."""
    resolved_profile = profile if profile is not None else antigravity_profile()
    client, _name, deadline = _start_client(
        resolved_profile, model or "", cancel_event, timeout_s, binary=binary
    )
    try:
        init_id = client.request(
            "initialize",
            {"protocolVersion": 1, "capabilities": {}, "clientInfo": {"name": "luna", "version": "3.2.0"}},
            deadline,
        )
        client.wait(init_id, deadline)
        new_id = client.request("session/new", {"cwd": os.getcwd(), "mcpServers": []}, deadline)
        result = client.wait(new_id, deadline).get("result") or {}
        session_id = result.get("sessionId")
        if not session_id:
            raise AntigravityError("ACP session/new did not return a sessionId.")
        chunks: List[str] = []
        prompt_id = client.request(
            "session/prompt",
            {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": str(prompt or "")}],
            },
            deadline,
        )
        response = client.wait(prompt_id, deadline, chunks=chunks)
        text = _extract_text(response, "".join(chunks))
        if not text:
            raise AntigravityError("Antigravity ACP completed without returning text.")
        return text
    except (AntigravityError, RuntimeError):
        raise
    except Exception as exc:
        raise AntigravityError(f"Antigravity ACP request failed: {exc}") from exc
    finally:
        client.close()


def is_available() -> bool:
    """True when the official binary is present on this machine."""
    return bool(resolve_binary())
