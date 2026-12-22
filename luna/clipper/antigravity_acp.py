# SPDX-License-Identifier: MIT
# This file is part of Luna's clip pipeline. See luna/clipper/LICENSE and
# THIRD_PARTY_NOTICES.md for the upstream notice.

"""Antigravity ACP provider: official CLI login, isolated session profiles and JSON-RPC stdio client.

ACP (Agent Client Protocol) speaks JSON-RPC 2.0 over stdin/stdout. Every call
starts one child process, so a cancel or timeout can always tear it down cleanly.
"""
import json
import os
import queue
import re
import secrets
import selectors
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional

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
_LOGIN_SESSIONS: Dict[str, "_LoginSession"] = {}
_AUTH_URL_RE = re.compile(r"https://[^\s\"'<>]+")
_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
_INSTALL_JOB_ID_RE = re.compile(r"^[a-f0-9]{8,32}$")
_INSTALL_LOCK = threading.Lock()
_INSTALL_JOBS: Dict[str, Dict[str, Any]] = {}
_INSTALL_ACTIVE_JOB: Optional[str] = None
_INSTALL_MAX_JOBS = 20
_INSTALL_DOWNLOAD_MAX_BYTES = 2 * 1024 * 1024
_INSTALL_DOWNLOAD_TIMEOUT_S = 30.0
_INSTALL_EXEC_TIMEOUT_S = 300.0
_INSTALL_URLS = {
    "windows": "https://antigravity.google/cli/install.ps1",
    "posix": "https://antigravity.google/cli/install.sh",
}
_ENV_PERSISTER: Optional[Callable[[Dict[str, str]], None]] = None
_INSTALL_MESSAGES = {
    "download_error": "Gagal mengunduh installer resmi Antigravity CLI. Coba lagi atau isi Binary Path manual.",
    "install_error": "Instalasi gagal (jaringan/izin eksekusi). Coba install manual atau isi Binary Path.",
    "timeout": "Instalasi Antigravity CLI melebihi batas waktu. Coba lagi atau isi Binary Path manual.",
    "not_found": "Installer selesai tetapi Antigravity CLI tidak ditemukan. Isi Binary Path manual.",
}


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


def _is_windows() -> bool:
    return os.name == "nt"


def _is_executable_file(path: str) -> bool:
    if not os.path.isfile(path):
        return False
    if _is_windows():
        return True
    return os.access(path, os.X_OK)


def _default_binary_candidates() -> List[str]:
    if _is_windows():
        local = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
        profile = os.environ.get("USERPROFILE") or os.path.expanduser("~")
        return [
            os.path.join(local, "agy", "bin", "agy.exe"),
            os.path.join(profile, ".local", "bin", "agy.exe"),
        ]
    home = os.path.expanduser("~")
    return [
        os.path.join(home, ".local", "bin", "agy"),
        os.path.join(home, ".local", "bin", "antigravity"),
    ]


def _scan_installed_binary() -> Optional[str]:
    for name in _BINARY_NAMES:
        found = shutil.which(name)
        if found and _is_executable_file(found):
            return found
    for candidate in _default_binary_candidates():
        if _is_executable_file(candidate):
            return candidate
    return None


def resolve_binary(explicit: Optional[str] = None) -> Optional[str]:
    """Find the official Antigravity binary: explicit path, then agy, then antigravity on PATH."""
    configured = (explicit or "").strip() or antigravity_bin()
    if configured:
        expanded = os.path.expanduser(configured)
        if os.path.sep in expanded or (os.altsep and os.altsep in expanded):
            return expanded if _is_executable_file(expanded) else None
        return shutil.which(expanded)
    for name in _BINARY_NAMES:
        found = shutil.which(name)
        if found:
            return found
    for candidate in _default_binary_candidates():
        if _is_executable_file(candidate):
            return candidate
    return None


def profiles_root() -> str:
    return os.path.join(antigravity_data_root(), "profiles")


def profile_dirs(profile: Optional[str] = None) -> Dict[str, str]:
    """Isolated session folders for one profile (gemini dir and app data dir).

    The CLI resolves a relative --gemini-dir against $HOME, so pass an absolute path.
    --app-data-dir must stay relative and resolves inside the gemini dir.
    """
    name = normalize_profile(profile)
    base = os.path.join(profiles_root(), name)
    gemini_dir = os.path.join(base, "gemini")
    return {"gemini_dir": gemini_dir, "app_data_dir": os.path.join(gemini_dir, "app-data")}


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


def _environment_auth_available() -> bool:
    """True when the CLI can authenticate from an env key even without a Google session."""
    return any(
        os.getenv(name, "").strip()
        for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS")
    )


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
        "authenticated_hint": profile_looks_authenticated(active) or _environment_auth_available(),
        "install_supported": is_install_supported(),
        "install_running": is_install_running(),
        "error": None if binary else "Antigravity CLI not found. Install it or set ANTIGRAVITY_BIN.",
    }


# ---------------------------------------------------------------------------
# Opt-in Antigravity CLI installer (official Google script, hard-coded HTTPS)
# ---------------------------------------------------------------------------


def _platform_key() -> Optional[str]:
    if _is_windows():
        return "windows"
    if sys.platform == "darwin" or sys.platform.startswith("linux"):
        return "posix"
    return None


def _install_shell() -> Optional[str]:
    if _is_windows():
        for name in ("powershell", "pwsh"):
            if shutil.which(name):
                return name
        return None
    if shutil.which("bash"):
        return "bash"
    return None


def is_install_supported() -> bool:
    """True when this OS has the runtime shell the official installer needs."""
    return _platform_key() is not None and _install_shell() is not None


def is_install_running() -> bool:
    with _INSTALL_LOCK:
        active = _INSTALL_ACTIVE_JOB
        job = _INSTALL_JOBS.get(active) if active else None
        return bool(job and job.get("status") == "running")


def set_env_persister(persister: Optional[Callable[[Dict[str, str]], None]]) -> None:
    """Register the .env writer used after a successful install (keeps app lock)."""
    global _ENV_PERSISTER
    _ENV_PERSISTER = persister


def _persist_antigravity_bin(path: str, persister: Optional[Callable[[Dict[str, str]], None]] = None) -> None:
    writer = persister or _ENV_PERSISTER
    if writer is None:
        from ..app import _update_env_file as writer
    writer({"ANTIGRAVITY_BIN": path})
    os.environ["ANTIGRAVITY_BIN"] = path


def _new_install_job_id() -> str:
    return secrets.token_hex(6)


def _install_job_snapshot(job: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "job_id": job["job_id"],
        "status": job["status"],
        "stage": job["stage"],
        "message": job["message"],
        "binary_found": bool(job.get("binary_path")),
        "binary_path": job.get("binary_path"),
    }


def get_install_job(job_id: str) -> Optional[Dict[str, Any]]:
    """Return a job snapshot, raising ValueError for malformed ids."""
    cleaned = str(job_id or "").strip()
    if not _INSTALL_JOB_ID_RE.fullmatch(cleaned):
        raise ValueError("job_id tidak valid")
    with _INSTALL_LOCK:
        job = _INSTALL_JOBS.get(cleaned)
        return _install_job_snapshot(job) if job else None


def _update_install_job(job_id: str, **fields: Any) -> None:
    with _INSTALL_LOCK:
        job = _INSTALL_JOBS.get(job_id)
        if job is not None:
            job.update(fields)


def _cleanup_install_jobs() -> None:
    with _INSTALL_LOCK:
        while len(_INSTALL_JOBS) > _INSTALL_MAX_JOBS:
            for key in list(_INSTALL_JOBS):
                if key != _INSTALL_ACTIVE_JOB and _INSTALL_JOBS[key].get("status") != "running":
                    _INSTALL_JOBS.pop(key, None)
                    break
            else:
                break


def _download_install_script(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "Luna-Antigravity-Installer"})
    with urllib.request.urlopen(request, timeout=_INSTALL_DOWNLOAD_TIMEOUT_S) as response:
        final_url = response.geturl() if hasattr(response, "geturl") else url
        if not str(final_url).lower().startswith("https://"):
            raise AntigravityError("Installer URL tidak aman")
        status = getattr(response, "status", None) or response.getcode()
        if status != 200:
            raise AntigravityError(f"HTTP {status}")
        length_header = response.headers.get("Content-Length") if response.headers else None
        if length_header and length_header.isdigit() and int(length_header) > _INSTALL_DOWNLOAD_MAX_BYTES:
            raise AntigravityError("Skrip installer terlalu besar")
        chunks: List[bytes] = []
        total = 0
        while True:
            chunk = response.read(64 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > _INSTALL_DOWNLOAD_MAX_BYTES:
                raise AntigravityError("Skrip installer terlalu besar")
            chunks.append(chunk)
    script = b"".join(chunks)
    if not script.strip():
        raise AntigravityError("Skrip installer kosong")
    return script


def _installer_command(script_path: str) -> List[str]:
    if _is_windows():
        shell = _install_shell()
        if not shell:
            raise AntigravityError("PowerShell tidak ditemukan")
        return [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script_path]
    shell = _install_shell()
    if not shell:
        raise AntigravityError("bash tidak ditemukan")
    return [shell, script_path]


def _run_installer_job(
    job_id: str,
    url: str,
    persister: Optional[Callable[[Dict[str, str]], None]] = None,
) -> None:
    temp_dir: Optional[str] = None
    try:
        _update_install_job(
            job_id,
            stage="downloading",
            message="Mengunduh installer resmi Antigravity CLI...",
        )
        try:
            script = _download_install_script(url)
        except Exception:
            _update_install_job(
                job_id,
                status="error",
                stage="error",
                message=_INSTALL_MESSAGES["download_error"],
            )
            return

        temp_dir = tempfile.mkdtemp(prefix="luna-agy-install-")
        suffix = ".ps1" if _is_windows() else ".sh"
        script_path = os.path.join(temp_dir, "install" + suffix)
        with open(script_path, "wb") as handle:
            handle.write(script)

        _update_install_job(
            job_id,
            stage="installing",
            message="Menjalankan installer resmi Antigravity CLI...",
        )
        cmd = _installer_command(script_path)
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            _update_install_job(
                job_id,
                status="error",
                stage="error",
                message=_INSTALL_MESSAGES["install_error"],
            )
            return
        try:
            returncode = proc.wait(timeout=_INSTALL_EXEC_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            _terminate_tree(proc)
            _update_install_job(
                job_id,
                status="error",
                stage="error",
                message=_INSTALL_MESSAGES["timeout"],
            )
            return
        if returncode != 0:
            _update_install_job(
                job_id,
                status="error",
                stage="error",
                message=_INSTALL_MESSAGES["install_error"],
            )
            return

        _update_install_job(
            job_id,
            stage="verifying",
            message="Memeriksa lokasi Antigravity CLI...",
        )
        binary = _scan_installed_binary()
        if not binary:
            _update_install_job(
                job_id,
                status="error",
                stage="error",
                message=_INSTALL_MESSAGES["not_found"],
            )
            return
        try:
            _persist_antigravity_bin(binary, persister)
        except Exception:
            _update_install_job(
                job_id,
                status="error",
                stage="error",
                binary_path=binary,
                message=f"Antigravity CLI ditemukan di {binary}, tetapi gagal menyimpan ANTIGRAVITY_BIN ke .env. Isi Binary Path manual.",
            )
            return
        _update_install_job(
            job_id,
            status="done",
            stage="done",
            message="Antigravity CLI berhasil dipasang.",
            binary_path=binary,
        )
    except Exception:
        _update_install_job(
            job_id,
            status="error",
            stage="error",
            message=_INSTALL_MESSAGES["install_error"],
        )
    finally:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)
        global _INSTALL_ACTIVE_JOB
        with _INSTALL_LOCK:
            if _INSTALL_ACTIVE_JOB == job_id:
                _INSTALL_ACTIVE_JOB = None


def start_install(
    persister: Optional[Callable[[Dict[str, str]], None]] = None,
) -> Dict[str, Any]:
    """Start the official opt-in installer in a background thread."""
    global _INSTALL_ACTIVE_JOB
    platform_key = _platform_key()
    if not is_install_supported():
        raise AntigravityError(
            "Instalasi otomatis tidak didukung pada platform ini. Silakan install manual atau isi Binary Path."
        )
    with _INSTALL_LOCK:
        active = _INSTALL_ACTIVE_JOB
        existing = _INSTALL_JOBS.get(active) if active else None
        if existing and existing.get("status") == "running":
            raise AntigravityError("Instalasi Antigravity CLI sedang berjalan.")
        job_id = _new_install_job_id()
        while job_id in _INSTALL_JOBS:
            job_id = _new_install_job_id()
        job = {
            "job_id": job_id,
            "status": "running",
            "stage": "starting",
            "message": "Memulai instalasi Antigravity CLI...",
            "binary_path": None,
        }
        _INSTALL_JOBS[job_id] = job
        _INSTALL_ACTIVE_JOB = job_id
        snapshot = _install_job_snapshot(job)
    _cleanup_install_jobs()
    url = _INSTALL_URLS[platform_key or "posix"]
    worker = threading.Thread(
        target=_run_installer_job,
        args=(job_id, url, persister),
        daemon=True,
        name=f"antigravity-install-{job_id}",
    )
    worker.start()
    return {"ok": True, **snapshot}


def _relative_dir_args(dirs: Dict[str, str]) -> List[str]:
    """Absolute gemini dir keeps profiles isolated; app-data-dir must be a relative name."""
    return [
        f"--gemini-dir={dirs['gemini_dir']}",
        "--app-data-dir=app-data",
    ]


def _profile_cwd(profile: str) -> str:
    return os.path.dirname(profile_dirs(profile)["gemini_dir"])


def _login_command(binary: str, profile: str) -> List[str]:
    del profile  # profile folders are passed with environment variables for `agy login`
    return [binary, "login", "--no-browser"]


def _login_env(profile: str) -> Dict[str, str]:
    dirs = profile_dirs(profile)
    env = os.environ.copy()
    env["ANTIGRAVITY_GEMINI_DIR"] = dirs["gemini_dir"]
    env["ANTIGRAVITY_APP_DATA_DIR"] = dirs["app_data_dir"]
    return env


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


class _LoginSession:
    """One interactive `acp --login` child waiting for the pasted OAuth code."""

    def __init__(self, profile: str, proc: subprocess.Popen, timeout_s: float):
        self.profile = profile
        self.proc = proc
        self.timeout_s = timeout_s
        self.deadline = time.monotonic() + timeout_s
        self.auth_url: Optional[str] = None
        self.error: Optional[str] = None
        self.url_ready = threading.Event()
        self.done = threading.Event()
        self._pending_url: Optional[str] = None
        self._url_timer: Optional[threading.Timer] = None
        self._timer = threading.Timer(timeout_s, self._expire)
        self._timer.daemon = True
        self._timer.start()
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()

    def _confirm_pending_url(self, url: str) -> None:
        if self.auth_url is None and self._pending_url == url:
            self.auth_url = url
            self.url_ready.set()

    def _cancel_pending_url(self) -> None:
        self._pending_url = None
        if self._url_timer is not None:
            self._url_timer.cancel()
            self._url_timer = None

    def _accept_url(self, url: str) -> None:
        self._cancel_pending_url()
        if self.auth_url is None and url:
            self.auth_url = url
            self.url_ready.set()

    def _pump(self) -> None:
        buf = ""
        try:
            stream = self.proc.stdout
            while True:
                chunk = stream.read(1)
                if not chunk:
                    break
                text = chunk.decode("utf-8", "replace") if isinstance(chunk, (bytes, bytearray)) else str(chunk)
                buf = (buf + text)[-8192:]
                if self.auth_url is None:
                    cleaned = _ANSI_ESCAPE_RE.sub("", buf)
                    match = _AUTH_URL_RE.search(cleaned)
                    if match:
                        url = match.group(0).rstrip(".,);")
                        if match.end() < len(cleaned):
                            self._accept_url(url)
                        else:
                            self._pending_url = url
                            if self._url_timer is not None:
                                self._url_timer.cancel()
                            timer = threading.Timer(0.15, self._confirm_pending_url, args=(url,))
                            timer.daemon = True
                            self._url_timer = timer
                            timer.start()
                    else:
                        self._cancel_pending_url()
        except Exception:
            pass
        finally:
            if self.auth_url is None and self._pending_url:
                self._accept_url(self._pending_url)
            self._cancel_pending_url()
            self.url_ready.set()

    def _expire(self) -> None:
        if self.done.is_set():
            return
        self.error = (
            f"Login timed out after {int(self.timeout_s)}s. "
            "Complete the Google sign-in in the browser and try again."
        )
        _remove_session(self.profile, self)
        _terminate_tree(self.proc)


def _remove_session(profile: str, session: "_LoginSession") -> None:
    with _LOGIN_LOCK:
        if _LOGIN_SESSIONS.get(profile) is session:
            _LOGIN_SESSIONS.pop(profile, None)


def _close_session(profile: str, session: "_LoginSession") -> None:
    session._timer.cancel()
    session._cancel_pending_url()
    session.done.set()
    _remove_session(profile, session)
    for stream in (session.proc.stdin, session.proc.stdout):
        try:
            if stream is not None:
                stream.close()
        except Exception:
            pass


def start_login(
    profile: Optional[str] = None,
    timeout_s: Optional[float] = None,
    binary: Optional[str] = None,
) -> Dict[str, Any]:
    """Start `agy login --no-browser` and return the official Google sign-in URL.

    The child waits on stdin for the authorization code the user copies back from the
    browser. We only parse the sign-in URL and never read, log or copy OAuth tokens.
    """
    name = normalize_profile(profile)
    binary = binary or resolve_binary()
    if not binary:
        raise AntigravityError("Antigravity CLI not found. Install it or set ANTIGRAVITY_BIN.")
    ensure_profile(name)
    timeout = float(timeout_s or antigravity_timeout_s())
    with _LOGIN_LOCK:
        existing = _LOGIN_SESSIONS.get(name)
        if existing is not None:
            if existing.error or existing.proc.poll() is not None:
                _LOGIN_SESSIONS.pop(name, None)
                existing._timer.cancel()
                existing.done.set()
                existing = None
        if existing is not None:
            raise AntigravityError(f"A login is already running for profile '{name}'.")
        try:
            proc = subprocess.Popen(
                _login_command(binary, name),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=_profile_cwd(name),
                env=_login_env(name),
                bufsize=0,
            )
        except FileNotFoundError as exc:
            raise AntigravityError(f"Antigravity CLI not found: {binary}") from exc
        session = _LoginSession(name, proc, timeout)
        _LOGIN_SESSIONS[name] = session

    session.url_ready.wait(timeout=min(timeout, 30.0))
    if session.error:
        _close_session(name, session)
        raise AntigravityError(session.error)
    if session.auth_url:
        return {
            "ok": True,
            "profile": name,
            "auth_url": session.auth_url,
            "needs_code": True,
            "message": (
                f"Complete the Google sign-in for profile '{name}' in the browser, "
                "then paste the callback URL or authorization code."
            ),
        }
    rc = proc.poll()
    _close_session(name, session)
    if rc is None:
        _terminate_tree(proc)
        raise AntigravityError("Antigravity login did not print a sign-in URL. Try again.")
    raise AntigravityError(
        f"Antigravity login exited with code {rc}. "
        "Finish the Google sign-in in the browser and try again."
    )


def complete_login(profile: Optional[str] = None, code: str = "") -> Dict[str, Any]:
    """Send the pasted authorization code (or callback URL) to the waiting login child."""
    name = normalize_profile(profile)
    cleaned = str(code or "").strip()
    if not cleaned:
        raise ValueError("Paste the callback URL or authorization code from the browser.")
    if any(ch in cleaned for ch in ("\r", "\n", "\x00")) or len(cleaned) > 8192:
        raise ValueError("The authorization code must be a single line of at most 8192 characters.")
    with _LOGIN_LOCK:
        session = _LOGIN_SESSIONS.get(name)
    if session is None:
        raise AntigravityError(
            f"No login is in progress for profile '{name}'. Start the Google login again."
        )
    if session.error:
        _close_session(name, session)
        raise AntigravityError(session.error)
    try:
        session.proc.stdin.write((cleaned + "\n").encode("utf-8"))
        session.proc.stdin.flush()
    except (BrokenPipeError, OSError, ValueError) as exc:
        _close_session(name, session)
        _terminate_tree(session.proc)
        raise AntigravityError(
            "Antigravity login process closed before the code could be sent. Try again."
        ) from exc

    remaining = session.deadline - time.monotonic()
    try:
        if remaining <= 0:
            raise subprocess.TimeoutExpired("antigravity-login", 0)
        session.proc.wait(timeout=remaining)
    except subprocess.TimeoutExpired:
        _close_session(name, session)
        _terminate_tree(session.proc)
        raise AntigravityError(
            f"Login timed out after {int(session.timeout_s)}s. "
            "Complete the Google sign-in in the browser and try again."
        )
    _close_session(name, session)
    if session.error:
        raise AntigravityError(session.error)
    if session.proc.returncode != 0:
        raise AntigravityError(
            f"Antigravity login exited with code {session.proc.returncode}. "
            "Finish the Google sign-in in the browser and try again."
        )
    return {"ok": True, "profile": name, "message": f"Logged in profile '{name}'."}


def _stdio_command(binary: str, profile: str, model: str = "") -> List[str]:
    del model  # `agy acp --stdio` does not accept --model; set it via ACP session/set_model.
    return [binary, "acp", "--stdio", *_relative_dir_args(profile_dirs(profile))]


class _AcpClient:
    """One-shot JSON-RPC 2.0 client over a child process's stdio pipes."""

    def __init__(self, proc: subprocess.Popen, cancel_event: Optional[threading.Event] = None):
        self.proc = proc
        self.cancel_event = cancel_event
        self.next_id = 0
        self.read_buf = bytearray()
        self.selector = None
        self.use_selector = False
        self._read_queue: Optional["queue.Queue[bytes]"] = None
        self._reader: Optional[threading.Thread] = None
        if proc.stdout is not None:
            if os.name != "nt":
                try:
                    self.selector = selectors.DefaultSelector()
                    self.selector.register(proc.stdout, selectors.EVENT_READ)
                    self.use_selector = True
                except (OSError, ValueError):
                    self.selector = None
                    self.use_selector = False
            if not self.use_selector:
                self._read_queue = queue.Queue()
                self._reader = threading.Thread(
                    target=self._pump_stdout,
                    args=(proc.stdout, self._read_queue),
                    daemon=True,
                )
                self._reader.start()

    @staticmethod
    def _pump_stdout(stream: Any, out_queue: "queue.Queue[bytes]") -> None:
        read1 = getattr(stream, "read1", None)
        try:
            while True:
                chunk = read1(4096) if callable(read1) else stream.read(4096)
                if not chunk:
                    out_queue.put(b"")
                    break
                out_queue.put(chunk)
        except Exception:
            out_queue.put(b"")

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
                if self._read_queue is None:
                    raise AntigravityError("ACP session has no stdout pipe.")
                try:
                    chunk = self._read_queue.get(timeout=min(0.2, remaining))
                except queue.Empty:
                    continue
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


def _extract_models(session_result: Dict[str, Any]) -> tuple[str, List[Dict[str, str]]]:
    models_obj = session_result.get("models")
    items: List[Dict[str, str]] = []
    current = ""
    if isinstance(models_obj, dict):
        current = str(models_obj.get("currentModelId") or "").strip()
        raw_list = models_obj.get("availableModels") or []
        if isinstance(raw_list, list):
            for entry in raw_list:
                if not isinstance(entry, dict):
                    continue
                model_id = str(entry.get("modelId") or entry.get("id") or "").strip()
                if not model_id:
                    continue
                name = str(entry.get("name") or model_id).strip()
                items.append({"id": model_id, "name": name})
    if not items:
        for opt in session_result.get("configOptions") or []:
            if not isinstance(opt, dict) or opt.get("id") != "model":
                continue
            current = current or str(opt.get("currentValue") or "").strip()
            for entry in opt.get("options") or []:
                if not isinstance(entry, dict):
                    continue
                model_id = str(entry.get("value") or entry.get("id") or "").strip()
                if not model_id:
                    continue
                name = str(entry.get("name") or model_id).strip()
                items.append({"id": model_id, "name": name})
    return current, items


def _set_session_model(
    client: "_AcpClient",
    session_id: str,
    model: str,
    deadline: float,
) -> None:
    model_id = (model or "").strip()
    if not model_id:
        return
    req_id = client.request(
        "session/set_model",
        {"sessionId": session_id, "modelId": model_id},
        deadline,
    )
    client.wait(req_id, deadline)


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
        session_id = result.get("sessionId")
        if not session_id:
            raise AntigravityError("ACP session/new did not return a sessionId.")
        current_model, available_models = _extract_models(result)
        selected_model = (model or "").strip()
        if selected_model:
            _set_session_model(client, session_id, selected_model, deadline)
            current_model = selected_model
        return {
            "ok": True,
            "profile": name,
            "current_model": current_model,
            "models": available_models,
            "message": f"Connected to Antigravity ACP on profile '{name}'.",
        }
    except (AntigravityError, RuntimeError):
        raise
    except Exception as exc:
        raise AntigravityError(f"Antigravity ACP handshake failed: {exc}") from exc
    finally:
        client.close()


def list_models(
    profile: Optional[str] = None,
    timeout_s: Optional[float] = None,
    binary: Optional[str] = None,
) -> Dict[str, Any]:
    """List models advertised by Antigravity ACP session/new for a profile."""
    return handshake(profile=profile, timeout_s=timeout_s, binary=binary)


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


def _normalize_usage(raw: Any) -> Dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    mapping = {
        "inputTokens": "input_tokens",
        "outputTokens": "output_tokens",
        "thoughtTokens": "thoughts_tokens",
        "cachedReadTokens": "cached_read_tokens",
        "cachedWriteTokens": "cached_write_tokens",
        "totalTokens": "total_tokens",
    }
    out: Dict[str, int] = {}
    for src, dst in mapping.items():
        val = raw.get(src)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            out[dst] = int(val)
    return out


def complete(
    prompt: str,
    cancel_event: Optional[threading.Event] = None,
    profile: Optional[str] = None,
    model: Optional[str] = None,
    timeout_s: Optional[float] = None,
    binary: Optional[str] = None,
    usage_out: Optional[Dict[str, Any]] = None,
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
        current_model, _models = _extract_models(result)
        selected_model = (model or "").strip()
        if selected_model:
            _set_session_model(client, session_id, selected_model, deadline)
            current_model = selected_model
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
        if usage_out is not None:
            res_obj = response.get("result") or {}
            usage_out.clear()
            usage_out.update(_normalize_usage(res_obj.get("usage")))
            if current_model:
                usage_out["model_used"] = current_model
            stop_reason = res_obj.get("stopReason")
            if isinstance(stop_reason, str) and stop_reason:
                usage_out["finish_reason"] = stop_reason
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
