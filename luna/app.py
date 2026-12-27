# Copyright (C) 2026 Miqdad
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# This file is part of Luna. See LICENSE and NOTICE at the repository root.

import asyncio
import copy
from contextlib import asynccontextmanager
import html
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass
import ipaddress
import tempfile
import time
import urllib.parse
import uuid
import zipfile
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple

import requests
import yt_dlp
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, BackgroundTasks, Query, Request
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator

PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(PACKAGE_DIR)

# Load environment variables
load_dotenv(os.path.join(BASE_DIR, ".env"))

# Ensure ffmpeg in PATH
os.environ["PATH"] += os.pathsep + r"C:\ffmpeg\bin"
# The start scripts run .venv/bin/python without activating the venv, so deno from
# requirements.txt (yt-dlp solves YouTube's JS challenge with it) is not on PATH otherwise.
os.environ["PATH"] = os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"]
if not shutil.which("deno"):
    print("[setup] deno not found: YouTube downloads will fail or be throttled. Run the installer again.", flush=True)

from .ffmpeg_setup import ensure_ffmpeg

ensure_ffmpeg()

from .clipper import generate_shorts
from .clipper.clipper import _get_encoder_flags
from .clipper.config import (
    DEFAULT_GEMINI_MODEL,
    DEFAULT_OPENAI_BASE_URL,
    antigravity_bin,
    antigravity_model,
    antigravity_profile,
    antigravity_timeout_s,
    clip_language,
    default_fast_partial,
    PROXY_PASSWORD_MASK,
    mask_proxy_url,
    network_proxy,
    normalize_proxy_url,
    requests_proxies,
    elevenlabs_base_url,
    elevenlabs_stt_model,
    free_fast_mode,
    llm_provider,
    local_whisper_device,
    nav_layout,
    normalize_clip_language,
    normalize_nav_layout,
    normalize_studio_background,
    normalize_ui_theme,
    normalize_whisper_device,
    openai_base_url,
    openai_model,
    studio_background,
    transcribe_provider,
    transcribe_provider_label,
    ui_theme,
)
from .clipper.fast_http import caption_api_options
from .clipper.downloader import (
    CLIPPER_FORMAT_SORT,
    YOUTUBE_FORMAT_SORT,
    YTDLP_DOWNLOAD_TUNING,
    ActiveLivestreamError,
    create_youtube_dl,
    is_kick_url,
    prune_video_cache,
    reject_active_livestream_filter,
    source_cache_id,
)
from .clipper.highlights import clean_caption
from .cookies import (
    inspect_cookies_file,
    is_age_restricted_error,
    run_ydl_with_cookie_fallback,
    youtube_cookie_file,
)
from .updater import (
    apply_update as run_app_update,
    check_for_updates as check_app_updates,
    schedule_server_restart,
)
from .storage_manager import (
    CATEGORY_MAP,
    get_storage_root,
    get_category_folder,
    get_workspace_folder,
    format_media_filename,
    invalidate_storage_root_cache,
    is_writable,
    sanitize_name,
)
from .vault_service import (
    get_folder_lock as get_vault_folder_lock,
    save_media_metadata,
    save_project_metadata,
    list_vault_items,
    list_vault_projects,
    rename_vault_project,
    rename_vault_item,
    delete_vault_project,
    get_next_workspace_index,
    delete_vault_item,
    get_storage_stats,
    workspace_name_taken,
)

OUTPUT_DIR = os.path.join(BASE_DIR, "output")
STATIC_DIR = os.path.join(BASE_DIR, "static")
TEMPLATES_DIR = os.path.join(PACKAGE_DIR, "templates")
ASSETS_DIR = os.path.join(PACKAGE_DIR, "assets")

os.makedirs(OUTPUT_DIR, exist_ok=True)
os.makedirs(STATIC_DIR, exist_ok=True)
os.makedirs(TEMPLATES_DIR, exist_ok=True)
os.makedirs(ASSETS_DIR, exist_ok=True)

logger = logging.getLogger(__name__)


def _cli_value(flag: str) -> Optional[str]:
    """Read --flag value from argv, for uvicorn started with explicit flags."""
    argv = sys.argv
    for index, item in enumerate(argv):
        if item == flag and index + 1 < len(argv):
            return argv[index + 1]
        if item.startswith(flag + "="):
            return item.split("=", 1)[1]
    return None


def _startup_banner() -> str:
    """Human-readable URL line printed once the server is ready.

    Uvicorn reports the bind address (127.0.0.1), which reads as a different site to
    people who typed localhost. Both work, so show both. CLI flags win over env vars,
    matching how uvicorn was invoked.
    """
    port = (_cli_value("--port") or os.getenv("LUNA_PORT", "8000")).strip() or "8000"
    host = (_cli_value("--host") or os.getenv("LUNA_HOST", "127.0.0.1")).strip().lower() or "127.0.0.1"
    if host in ("127.0.0.1", "localhost", "::1", "0.0.0.0", "::"):
        return f"Luna is running: http://127.0.0.1:{port}  or  http://localhost:{port}"
    return f"Luna is running: http://{host}:{port}  (or http://localhost:{port} if it is the same machine)"


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # "uvicorn.error" is where uvicorn's own startup lines go, so the banner lands in
    # the same stream and ordering. In tests (no uvicorn logging config) INFO is
    # dropped by the root logger, so the suite stays quiet.
    logging.getLogger("uvicorn.error").info(_startup_banner())
    restored = _restore_jobs()
    if restored:
        logger.info(f"Restored {restored} job(s) from {OUTPUT_DIR}")
    stop = threading.Event()
    threading.Thread(target=_persist_jobs_loop, args=(stop,), daemon=True, name="luna-job-saver").start()
    yield
    stop.set()


app = FastAPI(
    title="Luna: Multi-Platform Media & AI Shorts Web Studio",
    lifespan=_lifespan,
)


def allowed_hosts() -> List[str]:
    """Host headers Luna answers to. Anything else is rejected, which blocks DNS rebinding."""
    extra = [h.strip() for h in os.getenv("LUNA_ALLOWED_HOSTS", "").split(",") if h.strip()]
    return ["localhost", "127.0.0.1", "[::1]", *extra]


app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts())


_MUTATING_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _origin_is_allowed(origin: str) -> bool:
    """Return True only when an Origin header matches Luna's local host allowlist."""
    parsed = urllib.parse.urlparse((origin or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower().strip("[]")
    allowed = {h.lower().strip("[]") for h in allowed_hosts()}
    return "*" in allowed or host in allowed


@app.middleware("http")
async def _reject_cross_origin_mutations(request: Request, call_next):
    """Block cross-origin browser CSRF on state-changing routes while preserving local/CLI calls."""
    if request.method in _MUTATING_HTTP_METHODS:
        origin = (request.headers.get("origin") or "").strip()
        if origin:
            if not _origin_is_allowed(origin):
                return JSONResponse(status_code=403, content={"detail": "Cross-origin requests are not allowed."})
        elif (request.headers.get("sec-fetch-site") or "").strip().lower() == "cross-site":
            return JSONResponse(status_code=403, content={"detail": "Cross-origin requests are not allowed."})
    return await call_next(request)

storage_root = get_storage_root()
os.makedirs(storage_root, exist_ok=True)


class DynamicStorageStaticFiles(StaticFiles):
    def lookup_path(self, path: str):
        # Resolve storage directories per call without mutating self.all_directories across requests.
        if path.startswith(("/", "\\")):
            return "", None
        curr_root = get_storage_root()
        dirs = [curr_root]
        fallback = os.path.abspath(OUTPUT_DIR)
        if fallback != os.path.abspath(curr_root) and os.path.exists(fallback):
            dirs.append(fallback)
        for directory in dirs:
            joined_path = os.path.join(directory, path)
            if self.follow_symlink:
                full_path = os.path.abspath(joined_path)
                base_dir = os.path.abspath(directory)
            else:
                full_path = os.path.realpath(joined_path)
                base_dir = os.path.realpath(directory)
            if os.path.commonpath([full_path, base_dir]) != str(base_dir):
                continue
            try:
                return full_path, os.stat(full_path)
            except (FileNotFoundError, NotADirectoryError):
                continue
        return "", None


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
app.mount("/assets", StaticFiles(directory=ASSETS_DIR), name="assets")
app.mount("/output", StaticFiles(directory=OUTPUT_DIR), name="output")
app.mount("/media-vault", DynamicStorageStaticFiles(directory=storage_root), name="media-vault")

from .antigravity_routes import router as antigravity_router  # noqa: E402

app.include_router(antigravity_router)

from .analyze_routes import router as analyze_router  # noqa: E402

app.include_router(analyze_router)

_JOBS_LOCK = threading.RLock()
jobs: Dict[str, Dict] = {}

# Cancellation is kept outside the job dict: a threading.Event cannot be JSON-encoded
# or deep-copied, and /api/status copies the dict while the worker mutates it.
job_cancel_events: Dict[str, threading.Event] = {}
job_finished: set = set()
# The request each job was started with, so a failed job can be retried after a restart.
job_requests: Dict[str, Dict] = {}

JOB_FILE = "job.json"
INTERRUPTED_ERROR = "Interrupted by a server restart. Retry to continue from what was already downloaded."


async def _snapshot_job(job_id: str) -> Optional[Dict[str, Any]]:
    """Return a consistent deep copy of a job dict, retrying briefly if a worker mutates it mid-copy."""
    for _ in range(3):
        with _JOBS_LOCK:
            job = jobs.get(job_id)
            if job is None:
                return None
            try:
                return copy.deepcopy(job)
            except RuntimeError:
                pass
        await asyncio.sleep(0.01)
    with _JOBS_LOCK:
        job = jobs.get(job_id)
        return dict(job) if job is not None else None


def _save_job(job_id: str) -> None:
    """Write output/<job>/job.json. Write-then-rename, so a crash never leaves half a file."""
    with _JOBS_LOCK:
        job = jobs.get(job_id)
        if job is None:
            return
        req_copy = job_requests.get(job_id)
        try:
            data = json.dumps({"job": copy.deepcopy(job), "request": req_copy})
        except RuntimeError:
            return  # the worker changed the dict mid-copy; the next save picks it up
    folder = os.path.join(OUTPUT_DIR, job_id)
    os.makedirs(folder, exist_ok=True)
    tmp = os.path.join(folder, JOB_FILE + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(data)
    os.replace(tmp, os.path.join(folder, JOB_FILE))


def _persist_jobs_loop(stop: threading.Event, interval: float = 2.0) -> None:
    """Save running jobs every few seconds; the worker saves the final state itself."""
    while not stop.wait(interval):
        for job_id in list(jobs):
            job = jobs.get(job_id) or {}
            if job_id in job_finished or job.get("cancelled"):
                continue
            try:
                _save_job(job_id)
            except OSError as e:
                logger.warning(f"Could not save job {job_id}: {e}")


def _restore_jobs() -> int:
    """Load saved jobs. Anything still queued or running died with the old process."""
    restored = 0
    saved = []
    try:
        for name in os.listdir(OUTPUT_DIR):
            path = os.path.join(OUTPUT_DIR, name, JOB_FILE)
            if re.fullmatch(r"[0-9a-f]{8}", name) and name not in jobs and os.path.isfile(path):
                saved.append((os.path.getmtime(path), name, path))
    except OSError:
        return 0
    # Oldest first, so _prune_old_jobs evicts in age order as it does for live jobs.
    for _, name, path in sorted(saved):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        job = data.get("job") if isinstance(data, dict) else None
        if not isinstance(job, dict) or job.get("id") != name:
            continue
        interrupted = job.get("status") in ("queued", "processing")
        if interrupted:
            job.update(status="failed", error=INTERRUPTED_ERROR, download_speed="", download_eta="")
            job.setdefault("logs", []).append(f"Error: {INTERRUPTED_ERROR}")
        jobs[name] = job
        if isinstance(data.get("request"), dict):
            job_requests[name] = data["request"]
        job_finished.add(name)
        if interrupted:
            try:
                _save_job(name)
            except OSError:
                pass
        restored += 1
    return restored


def _cleanup_job_output(job_id: str) -> None:
    """Remove the temporary output folder for a job (vault copies are untouched)."""
    folder = os.path.join(OUTPUT_DIR, job_id)
    if os.path.isdir(folder):
        shutil.rmtree(folder, ignore_errors=True)


def _prune_old_jobs(max_keep: int = 50):
    """Drop the oldest terminal jobs once the registry grows past max_keep.

    Only jobs whose worker has already returned are eligible: a cancelled job can
    still be encoding, and evicting it used to raise KeyError inside the worker.
    """
    if len(jobs) <= max_keep:
        return
    terminal_keys = [
        k for k, v in jobs.items()
        if v.get("status") in ("completed", "failed", "cancelled") and k in job_finished
    ]
    for k in terminal_keys:
        if len(jobs) <= max_keep:
            break
        jobs.pop(k, None)
        job_cancel_events.pop(k, None)
        job_requests.pop(k, None)
        job_finished.discard(k)
        _cleanup_job_output(k)


def cleanup_expired_jobs(max_age_hours: float = 24.0, max_age_days: Optional[int] = None) -> int:
    """Delete output/<job> folders older than max_age_hours (default 24h) that no live job owns.

    Media Vault keeps its own copy of everything that was saved, so these folders are
    only transient crash/working leftovers. Only 8-hex job ids are touched.
    """
    age_seconds = (max_age_days * 86400.0) if max_age_days is not None else (float(max_age_hours) * 3600.0)
    cutoff = time.time() - max(0.0, age_seconds)
    removed = 0
    try:
        entries = os.listdir(OUTPUT_DIR)
    except OSError:
        return 0
    for name in entries:
        if not re.fullmatch(r"[0-9a-f]{8}", name):
            continue
        path = os.path.join(OUTPUT_DIR, name)
        if not os.path.isdir(path) or name in jobs:
            continue
        try:
            if os.path.getmtime(path) >= cutoff:
                continue
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
        except OSError:
            continue
    if removed:
        logger.info(f"Removed {removed} expired job folder(s) from {OUTPUT_DIR}")
    uploads_dir = os.path.join(OUTPUT_DIR, "_uploads")
    if os.path.isdir(uploads_dir):
        active_uploads = {
            (job_requests.get(jid) or {}).get("local_video_id")
            for jid, jinfo in jobs.items()
            if jinfo.get("status") in ("queued", "processing")
        }
        try:
            upload_entries = os.listdir(uploads_dir)
        except OSError:
            upload_entries = []
        for uname in upload_entries:
            if not re.fullmatch(r"[0-9a-f]{8,32}", uname) or uname in active_uploads:
                continue
            upath = os.path.join(uploads_dir, uname)
            if not os.path.isdir(upath):
                continue
            try:
                if os.path.getmtime(upath) < cutoff:
                    shutil.rmtree(upath, ignore_errors=True)
            except OSError:
                continue
    return removed


def external_url_problem(url: str) -> Optional[str]:
    """Return a user-facing reason a URL is not allowed, or None when it is fine.

    Rejects hosts that resolve to a non-public address (SSRF prevention) and tells
    the difference between "that address is blocked" and "the network is down",
    which used to collapse into the misleading "URL is invalid".
    """
    if not url or not isinstance(url, str) or not url.strip():
        return "Enter a video link first."
    url = url.strip()
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return "That link is not a valid URL."
    if parsed.scheme not in ("http", "https"):
        return "The link must start with http:// or https://."
    hostname = parsed.hostname
    if not hostname:
        return "That link has no host name."
    hostname_lower = hostname.lower().strip("[]")
    # yt-dlp would fetch any URL it is given, so only hand it the sites Luna supports.
    if detect_platform(url) == "unknown":
        return "Only YouTube, Kick, TikTok and Instagram links are supported."
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return "That link has an invalid port."
    try:
        infos = socket.getaddrinfo(hostname_lower, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        # A proxy resolves the name itself, and sites an ISP blocks often fail local DNS on
        # purpose. The host already passed the supported-platform list above.
        if network_proxy():
            return None
        return "Could not reach that site. Check your internet connection and try again."
    if not infos:
        return "Could not reach that site. Check your internet connection and try again."
    for info in infos:
        address = str(info[4][0]).split("%")[0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return "That address is not allowed."
        if not ip.is_global:
            return "That address is not allowed."
    return None


def is_safe_external_url(url: str) -> bool:
    """True when the URL is http(s) and its host resolves to a public address."""
    return external_url_problem(url) is None


_NETWORK_ERROR_HINTS = (
    "getaddrinfo", "name or service not known", "temporary failure in name resolution",
    "nodename nor servname", "no address associated", "network is unreachable",
    "no route to host", "connection refused", "connection reset", "connection aborted",
    "connection error", "timed out", "urlopen error", "unable to download webpage",
    "unable to download video", "unable to connect", "errno 11001", "errno 10054",
    "errno 10060", "ssl:", "certificate verify failed", "[errno 2] no such file or directory",
)


def friendly_error_message(
    exc: BaseException,
    cookie_info: Optional[Dict[str, Any]] = None,
) -> str:
    """Translate a technical download/provider error into something the user can act on.

    yt-dlp reports things like "[Errno 2] No such file or directory: ...part-Frag7"
    when the network drops mid-fragment; the raw text tells the user nothing.
    """
    raw = str(exc).strip()
    if isinstance(exc, ActiveLivestreamError):
        return raw
    text = raw.lower()
    if "this live event will begin" in text or "premieres in" in text:
        return (
            "This livestream or premiere has not started yet. "
            "Wait until it finishes, then try again."
        )
    if any(hint in text for hint in _NETWORK_ERROR_HINTS):
        return "The download was interrupted. Check your internet connection and try again."
    if is_age_restricted_error(exc):
        info = cookie_info if cookie_info is not None else inspect_cookies_file(
            os.path.join(BASE_DIR, "cookies.txt")
        )
        status = str(info.get("status") or "empty")
        if status == "no_youtube_login":
            return (
                "This YouTube video is age-restricted (18+). Your cookies.txt has no "
                "signed-in YouTube session; export cookies while logged into YouTube and "
                "upload in Settings > System Status."
            )
        if status == "expired":
            return (
                "This YouTube video is age-restricted (18+), and your YouTube login "
                "cookies have expired. Export fresh cookies while logged in and upload in "
                "Settings > System Status."
            )
        if status == "ready":
            return (
                "This YouTube video is age-restricted (18+), and YouTube rejected the "
                "current cookies.txt session. Re-export fresh cookies from a logged-in, "
                "age-verified account in Settings > System Status."
            )
        return (
            "This YouTube video is age-restricted (18+). Export valid Netscape cookies "
            "while logged into an age-verified YouTube account and upload in Settings > "
            "System Status."
        )
    if "sign in to confirm" in text or "not a bot" in text or ("cookies" in text and "sign" in text):
        return (
            "YouTube requested sign-in verification for this request. Normal public videos "
            "usually work without cookies; if this link is restricted or IP-blocked, upload "
            "a signed-in YouTube cookies.txt in Settings > System Status."
        )
    if "private video" in text or "video unavailable" in text or "this video is unavailable" in text:
        return "This video is private, deleted, or blocked in your region."
    if "empty media response" in text:
        return "This link cannot be read anymore. Instagram and TikTok links expire, so copy a fresh link and try again."
    if "http error 404" in text or "not found" in text:
        return "The video could not be found. Check the link and try again."
    if "http error 403" in text or "forbidden" in text:
        return "The site refused the download (403). Cookies in Settings may help for this video."
    if "unsupported url" in text:
        return "That link is not a supported video page."
    if "no space left" in text:
        return "The disk is full. Free some space and try again."
    if "permission denied" in text:
        return "Luna could not write to the output folder. Check its permissions."
    if raw:
        return raw[:240]
    return "The job failed for an unknown reason."


# Utilities
def sanitize_title(title: str) -> str:
    """Turn a media title into a safe file stem (reserved names, trailing dots, length)."""
    title = re.sub(r'#\S+', '', str(title or ""))
    cleaned = sanitize_name(title, max_length=80)
    return cleaned or "media"


def parse_timestamp(ts: str) -> float:
    """Parse "HH:MM:SS", "MM:SS" or plain seconds.

    Raises ValueError instead of silently returning 0.0, so a typo in the trim form
    becomes a 400 rather than a clip rendered at the wrong offset.
    """
    raw = str(ts or "").strip()
    if not raw:
        raise ValueError("Timestamp is empty")
    parts = raw.split(":")
    if len(parts) > 3:
        raise ValueError(f"Invalid timestamp: {ts!r}")
    try:
        values = [float(p) for p in parts]
    except ValueError:
        raise ValueError(f"Invalid timestamp: {ts!r}")
    for value in values:
        if value < 0:
            raise ValueError(f"Timestamp cannot be negative: {ts!r}")
    for value in values[1:]:
        if value >= 60:
            raise ValueError(f"Minutes and seconds must be below 60: {ts!r}")
    seconds = 0.0
    for value in values:
        seconds = seconds * 60 + value
    return seconds


def _run_ffmpeg(cmd: List[str], timeout_sec: float, cancel_event: Optional[threading.Event] = None) -> None:
    """Run an ffmpeg command, capturing stderr so the failure reason survives.

    The process is polled instead of blocking in subprocess.run so a cancel can
    terminate it, and the timeout keeps a stuck encode from pinning a worker forever.
    """
    deadline = time.time() + max(30.0, timeout_sec)
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except FileNotFoundError:
        raise RuntimeError("ffmpeg was not found. Install FFmpeg or let Luna download it on first run.")

    while True:
        if cancel_event is not None and cancel_event.is_set():
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
            raise RuntimeError("CANCELLED_BY_USER")
        try:
            _out, err = proc.communicate(timeout=1)
            break
        except subprocess.TimeoutExpired:
            if time.time() > deadline:
                proc.kill()
                _out, err = proc.communicate()
                raise RuntimeError(f"ffmpeg timed out after {int(timeout_sec)}s")
            continue

    if proc.returncode != 0:
        tail = (err or "").strip()[-2000:]
        raise RuntimeError(f"ffmpeg failed (exit {proc.returncode}): {tail or 'no stderr output'}")


def get_ytdl_base_opts(extra_opts=None):
    opts = {
        # Warnings stay on: they are the only sign that the JS challenge failed and YouTube throttled the download.
        "quiet": True,
        "format_sort": YOUTUBE_FORMAT_SORT,
        **YTDLP_DOWNLOAD_TUNING,
    }
    cookie_file = youtube_cookie_file(os.path.join(BASE_DIR, "cookies.txt"))
    if cookie_file:
        opts["cookiefile"] = cookie_file
    if extra_opts:
        opts.update(extra_opts)
    return opts


_PLATFORM_DOMAINS = {
    "youtube.com": "youtube",
    "youtu.be": "youtube",
    "tiktok.com": "tiktok",
    "instagram.com": "instagram",
    "instagr.am": "instagram",
    "kick.com": "kick",
}


def detect_platform(url: str) -> str:
    """Platform from the URL's host name, so "evil.example/?youtube.com" stays unknown."""
    try:
        host = (urllib.parse.urlparse(url.strip()).hostname or "").lower()
    except ValueError:
        return "unknown"
    for domain, platform in _PLATFORM_DOMAINS.items():
        if host == domain or host.endswith("." + domain):
            return platform
    return "unknown"


_YOUTUBE_SHORT_PATH_RE = re.compile(r"^/shorts/[A-Za-z0-9_-]+", re.IGNORECASE)


def is_youtube_short_url(url: str) -> bool:
    """Return True when url points to a youtube.com/shorts/<id> URL."""
    if detect_platform(url) != "youtube":
        return False
    try:
        path = urllib.parse.urlparse(url.strip()).path or ""
    except ValueError:
        return False
    return bool(_YOUTUBE_SHORT_PATH_RE.match(path))


_SHORT_BLOCKED_ACTIONS = {
    "type_yt_ai_clip": "AI Short Clips is unavailable for YouTube Shorts. Use Full HD Video instead.",
    "ai_clip": "AI Short Clips is unavailable for YouTube Shorts. Use Full HD Video instead.",
    "type_yt_clip": "Video Trimmer is unavailable for YouTube Shorts. Use Full HD Video instead.",
    "manual_clip": "Video Trimmer is unavailable for YouTube Shorts. Use Full HD Video instead.",
}


def _enforce_youtube_short_policy(req: "ProcessRequest") -> "ProcessRequest":
    """Reject AI clipping and Video Trimmer on YouTube Shorts and lock output aspect ratio to original."""
    if not is_youtube_short_url(req.url):
        return req
    detail = _SHORT_BLOCKED_ACTIONS.get(req.action)
    if detail:
        raise HTTPException(status_code=400, detail=detail)
    if req.aspect_ratio != "original":
        return req.model_copy(update={"aspect_ratio": "original"})
    return req


def _enforce_ai_clip_platform_policy(req: "ProcessRequest") -> None:
    """Reject URLs AI Clipper cannot clip, and keep Kick links in the modes that support them."""
    platform = detect_platform(req.url)
    if req.action not in ("type_yt_ai_clip", "ai_clip"):
        if platform == "kick" and req.action not in ("type_kick_video", "type_kick_mp3", "mp3"):
            raise HTTPException(status_code=400, detail="Kick links can be downloaded as video or MP3, or clipped in AI Clipper.")
        return
    if platform not in ("youtube", "kick"):
        raise HTTPException(
            status_code=400,
            detail="AI Clipper only supports YouTube URLs and Kick VODs. Use Downloader in Studio for Instagram or TikTok.",
        )
    if platform == "kick" and not source_cache_id(req.url.strip()):
        raise HTTPException(
            status_code=400,
            detail=(
                "AI Clipper needs a finished Kick VOD link (kick.com/<channel>/videos/<id>). "
                "Kick clips can be downloaded in Studio."
            ),
        )


def _safe_join(base_dir: str, *parts: str) -> str:
    base_abs = os.path.abspath(base_dir)
    candidate = os.path.abspath(os.path.join(base_abs, *parts))
    try:
        if os.path.commonpath([base_abs, candidate]) != base_abs:
            raise ValueError
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid path")
    return candidate


def _safe_output_job_dir(job_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", job_id or ""):
        raise HTTPException(status_code=400, detail="Invalid job ID")
    return _safe_join(OUTPUT_DIR, job_id)


def _safe_output_file(job_id: str, filename: str) -> str:
    if (
        not filename
        or filename != os.path.basename(filename)
        or any(sep in filename for sep in ("/", "\\"))
    ):
        raise HTTPException(status_code=400, detail="Invalid file name")
    return _safe_join(_safe_output_job_dir(job_id), filename)


def _path_is_inside(path: str, roots: List[str]) -> bool:
    target = os.path.realpath(os.path.abspath(os.path.normpath(path)))
    for root in roots:
        root_abs = os.path.realpath(os.path.abspath(root))
        try:
            if os.path.commonpath([root_abs, target]) == root_abs:
                return True
        except ValueError:
            continue
    return False


# Progress hook factory for yt-dlp & streaming downloads
def create_progress_hook(job_id: str, finished_pct: Optional[float] = None):
    stream_state = {"seen_video_only": False}

    def hook(d: dict):
        if job_id not in jobs:
            return
        if jobs.get(job_id, {}).get("cancelled"):
            raise RuntimeError("CANCELLED_BY_USER")
        event = job_cancel_events.get(job_id)
        if event is not None and event.is_set():
            raise RuntimeError("CANCELLED_BY_USER")
        if jobs.get(job_id, {}).get("stage") == "fetching_sections":
            return
        info_d = d.get("info_dict") or {}
        vcodec = info_d.get("vcodec")
        acodec = info_d.get("acodec")
        is_video_only = bool(vcodec and vcodec != "none" and acodec == "none")
        is_audio_only = bool(acodec and acodec != "none" and vcodec == "none")
        if is_video_only:
            stream_state["seen_video_only"] = True

        status = d.get("status")
        if status == "downloading":
            downloaded = d.get("downloaded_bytes", 0)
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            pct = 0.0
            if total and total > 0:
                pct = round((downloaded / total) * 100, 1)
            else:
                p_str = str(d.get("_percent_str", "")).strip().replace("%", "")
                try:
                    pct = round(float(p_str), 1)
                except (ValueError, TypeError):
                    frags = d.get("fragment_index")
                    frag_total = d.get("fragment_count")
                    if frags and frag_total:
                        pct = round((frags / frag_total) * 100, 1)

            pct = min(max(pct, 0.0), 99.9)
            if is_video_only:
                pct = round(pct * 0.88, 1)
            elif stream_state["seen_video_only"] and is_audio_only:
                pct = round(88.0 + (pct * 0.11), 1)

            speed = d.get("speed")
            speed_str = ""
            if speed:
                if speed >= 1024 * 1024:
                    speed_str = f"{speed / (1024 * 1024):.1f} MB/s"
                elif speed >= 1024:
                    speed_str = f"{speed / 1024:.0f} KB/s"
                else:
                    speed_str = f"{speed:.0f} B/s"

            eta = d.get("eta")
            # yt-dlp omits "eta" for some streams; derive it so the card still shows one.
            if eta is None and speed and total and total > downloaded:
                eta = (total - downloaded) / speed
            eta_str = ""
            if eta is not None:
                mins, secs = divmod(int(eta), 60)
                eta_str = f"{mins:02d}:{secs:02d}"

            frags_str = ""
            if d.get("fragment_index") and d.get("fragment_count"):
                frags_str = f"{d.get('fragment_index')}/{d.get('fragment_count')} frag"

            cur_stage = jobs.get(job_id, {}).get("stage")
            if cur_stage == "downloading_audio_signals":
                jobs[job_id]["progress"] = round(52.0 + pct * 0.10, 1)
            elif cur_stage == "extracting_audio":
                jobs[job_id]["progress"] = round(35.0 + pct * 0.05, 1)
            else:
                jobs[job_id]["progress"] = pct
            jobs[job_id]["step_progress"] = pct
            jobs[job_id]["updated_at"] = time.time()
            jobs[job_id]["download_speed"] = speed_str
            jobs[job_id]["download_eta"] = eta_str
            jobs[job_id]["download_frags"] = frags_str
            jobs[job_id]["downloaded_bytes"] = downloaded
            jobs[job_id]["total_bytes"] = total or 0
        elif status == "finished":
            jobs[job_id]["updated_at"] = time.time()
            jobs[job_id]["download_speed"] = ""
            jobs[job_id]["download_eta"] = ""
            jobs[job_id]["download_frags"] = ""
            cur_stage = jobs.get(job_id, {}).get("stage")
            if cur_stage == "downloading_audio_signals":
                jobs[job_id]["step_progress"] = 100.0
                jobs[job_id]["progress"] = max(float(jobs[job_id].get("progress") or 0.0), 62.0)
                return
            if cur_stage == "extracting_audio":
                jobs[job_id]["step_progress"] = 100.0
                jobs[job_id]["progress"] = max(float(jobs[job_id].get("progress") or 0.0), 40.0)
                return
            if is_video_only:
                # Audio stream runs next for video+audio formats; avoid marking 100% early.
                jobs[job_id]["progress"] = max(float(jobs[job_id].get("progress") or 0.0), 88.0)
                jobs[job_id]["step_progress"] = max(float(jobs[job_id].get("step_progress") or 0.0), 88.0)
                return
            jobs[job_id]["step_progress"] = 100.0
            if finished_pct is not None:
                # A job that still has to re-encode is not done when bytes stop.
                jobs[job_id]["progress"] = finished_pct
            elif jobs.get(job_id, {}).get("action") in ("type_yt_ai_clip", "ai_clip"):
                jobs[job_id]["progress"] = 25.0
            else:
                jobs[job_id]["progress"] = 100.0
    return hook


# Download engines
def _youtube_video_format_selector(quality: str = "1080", fps: str = "auto") -> str:
    """Select the requested quality tier while preferring the highest native FPS (e.g. 60 FPS)."""
    h = {"1080": 1080, "720": 720}.get(quality, 1080)
    return (
        f"bestvideo[height={h}][fps>=50]+bestaudio[format_note*=original]/"
        f"bestvideo[height={h}][fps>=50]+bestaudio/"
        f"bestvideo[height<={h}]+bestaudio[format_note*=original]/"
        f"bestvideo[height<={h}]+bestaudio/"
        f"best[height<={h}]/best"
    )


def download_youtube_video(
    url: str,
    output_dir: str,
    quality: str = "1080",
    progress_hook: Optional[Callable] = None,
    fps: str = "auto",
) -> str:
    base_opts = {
        "format": _youtube_video_format_selector(quality=quality, fps=fps),
        "outtmpl": os.path.join(output_dir, "video.%(ext)s"),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "match_filter": reject_active_livestream_filter,
    }
    if progress_hook:
        base_opts["progress_hooks"] = [progress_hook]
    opts = get_ytdl_base_opts(base_opts)

    def _run_download(cur_opts):
        with create_youtube_dl(cur_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            title = info.get("title", "video")
            clean = sanitize_title(title)
            for ext in ["mp4", "mkv", "webm"]:
                candidate = os.path.join(output_dir, f"video.{ext}")
                if os.path.exists(candidate):
                    dst = os.path.join(output_dir, f"{clean}.{ext}")
                    if os.path.exists(dst): os.remove(dst)
                    os.rename(candidate, dst)
                    return dst
            return ydl.prepare_filename(info)

    return run_ydl_with_cookie_fallback(opts, _run_download)


def download_instagram_reels(url: str, output_dir: str, progress_hook: Optional[Callable] = None) -> str:
    opts = {
        # "bestvideo" only considers video-only streams, so Instagram's separate
        # low-res DASH video won over the full-quality progressive MP4. bv* also
        # accepts combined streams, which keeps the original resolution.
        "format": "bv*+ba/b",
        "outtmpl": os.path.join(output_dir, "reels.%(ext)s"),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        **YTDLP_DOWNLOAD_TUNING,
    }
    if progress_hook:
        opts["progress_hooks"] = [progress_hook]
    with create_youtube_dl(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        title = info.get("title", "instagram_reels")
        clean = sanitize_title(title)
        for ext in ["mp4", "mkv", "webm", "mov"]:
            candidate = os.path.join(output_dir, f"reels.{ext}")
            if os.path.exists(candidate):
                dst = os.path.join(output_dir, f"{clean}.{ext}")
                if os.path.exists(dst): os.remove(dst)
                os.rename(candidate, dst)
                return dst
        return ydl.prepare_filename(info)


def download_tiktok_video(url: str, output_dir: str, progress_hook: Optional[Callable] = None) -> str:
    if "vt.tiktok.com" in url or "vm.tiktok.com" in url:
        try:
            url = _resolve_safe_redirect(url, {"User-Agent": "Mozilla/5.0"})
        except Exception:
            pass

    # Try yt-dlp impersonation
    for target in ["Chrome-136", "Firefox-135", "Edge-101"]:
        try:
            opts = {
                "format": "bestvideo[ext=mp4]+bestaudio/bestvideo+bestaudio/best",
                "outtmpl": os.path.join(output_dir, "video.%(ext)s"),
                "merge_output_format": "mp4",
                "noplaylist": True,
                "quiet": True,
                "impersonate": target,
                **YTDLP_DOWNLOAD_TUNING,
            }
            if progress_hook:
                opts["progress_hooks"] = [progress_hook]
            with create_youtube_dl(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                title = info.get("title", "tiktok")
                clean = sanitize_title(title)
                for ext in ["mp4", "mkv", "webm"]:
                    candidate = os.path.join(output_dir, f"video.{ext}")
                    if os.path.exists(candidate):
                        dst = os.path.join(output_dir, f"{clean}.{ext}")
                        if os.path.exists(dst): os.remove(dst)
                        os.rename(candidate, dst)
                        return dst
                return ydl.prepare_filename(info)
        except:
            continue

    # Fallback to tikwm with live progress
    try:
        r = requests.get(f"https://www.tikwm.com/api/?url={url}&hd=1", timeout=30, headers={"User-Agent": "Mozilla/5.0"}, proxies=requests_proxies())
        data = r.json()
        if data.get("code") == 0:
            video_url = data["data"].get("hdplay") or data["data"].get("play")
            title = data["data"].get("title", "tiktok")
            clean = sanitize_title(title)
            out_path = os.path.join(output_dir, f"{clean}.mp4")
            with requests.get(video_url, stream=True, timeout=120, proxies=requests_proxies()) as vr:
                total_len = int(vr.headers.get("content-length", 0))
                downloaded = 0
                t0 = time.time()
                with open(out_path, "wb") as f:
                    for chunk in vr.iter_content(chunk_size=512*1024):
                        if chunk:
                            f.write(chunk)
                            downloaded += len(chunk)
                            if progress_hook:
                                now = time.time()
                                dur = max(0.001, now - t0)
                                speed = downloaded / dur
                                eta = (total_len - downloaded) / speed if (total_len and speed > 0) else None
                                progress_hook({
                                    "status": "downloading",
                                    "downloaded_bytes": downloaded,
                                    "total_bytes": total_len,
                                    "speed": speed,
                                    "eta": eta,
                                })
            if progress_hook:
                progress_hook({"status": "finished"})
            return out_path
    except: pass

    raise RuntimeError("All TikTok download methods failed. Try another link.")


def _trim_thumbnail_borders(cover_path: str) -> None:
    """Strip symmetric YouTube pillarbox/letterbox bars baked into thumbnails."""
    try:
        from PIL import Image, ImageStat

        with Image.open(cover_path) as raw:
            im = raw.convert("RGB")
            w, h = im.size
            if w < 120 or h < 120:
                return

            def is_flat(box, max_mean=85.0):
                st = ImageStat.Stat(im.crop(box))
                return max(st.stddev) < 8.0 and max(st.mean) < max_mean

            left, right = 0, w
            while left < w // 3 and is_flat((left, 0, left + 1, h)):
                left += 1
            while right > (w * 2) // 3 and is_flat((right - 1, 0, right, h)):
                right -= 1

            top, bottom = 0, h
            while top < h // 3 and is_flat((0, top, w, top + 1)):
                top += 1
            while bottom > (h * 2) // 3 and is_flat((0, bottom - 1, w, bottom)):
                bottom -= 1

            r_pad = w - right
            b_pad = h - bottom
            crop_x = left > 8 and r_pad > 8 and abs(left - r_pad) <= 24 and (right - left) >= w * 0.45
            crop_y = top > 8 and b_pad > 8 and abs(top - b_pad) <= 24 and (bottom - top) >= h * 0.45

            if not (crop_x or crop_y):
                return

            nx1 = min(left + 2, w // 3) if crop_x else 0
            nx2 = max(right - 2, (w * 2) // 3) if crop_x else w
            ny1 = min(top + 2, h // 3) if crop_y else 0
            ny2 = max(bottom - 2, (h * 2) // 3) if crop_y else h

            if nx2 > nx1 + 60 and ny2 > ny1 + 60:
                im.crop((nx1, ny1, nx2, ny2)).save(cover_path, quality=92)
    except Exception:
        pass


def _download_thumbnail_file(thumb_url: str, output_dir: str, stem: str) -> str:
    """Download a remote video/audio thumbnail locally into output_dir, returning its path or ''."""
    if not thumb_url or not thumb_url.startswith(("http://", "https://")):
        return ""
    try:
        resp = requests.get(thumb_url, timeout=10, stream=True, proxies=requests_proxies())
        resp.raise_for_status()
        ctype = (resp.headers.get("content-type") or "").lower()
        if "webp" in ctype:
            ext = ".webp"
        elif "png" in ctype:
            ext = ".png"
        elif "jpeg" in ctype or "jpg" in ctype or "image/" in ctype:
            ext = ".jpg"
        else:
            return ""
        os.makedirs(output_dir, exist_ok=True)
        cover_path = os.path.join(output_dir, f"{stem}_cover{ext}")
        total = 0
        with open(cover_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > 10 * 1024 * 1024:
                    break
                f.write(chunk)
        if total == 0 or total > 10 * 1024 * 1024:
            if os.path.exists(cover_path):
                os.remove(cover_path)
            return ""
        _trim_thumbnail_borders(cover_path)
        return cover_path
    except Exception:
        return ""


def download_mp3(
    url: str,
    output_dir: str,
    progress_hook: Optional[Callable] = None,
    postprocessor_hook: Optional[Callable] = None,
    meta_out: Optional[Dict[str, Any]] = None,
) -> str:
    audio_fmt = "bestaudio[format_note*=original]/bestaudio/ba*/best"
    if is_kick_url(url):
        # Every Kick variant carries video, so take the smallest one instead of the full HD stream.
        audio_fmt = "bestaudio/worst"
    base_opts = {
        "format": audio_fmt,
        "outtmpl": os.path.join(output_dir, "audio.%(ext)s"),
        "noplaylist": True,
        "match_filter": reject_active_livestream_filter,
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "320"}],
    }
    if progress_hook:
        base_opts["progress_hooks"] = [progress_hook]
    if postprocessor_hook:
        base_opts["postprocessor_hooks"] = [postprocessor_hook]
    opts = get_ytdl_base_opts(base_opts)

    def _run_mp3(cur_opts):
        with create_youtube_dl(cur_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            title = info.get("title", "audio")
            thumb_url = info.get("thumbnail") or ""
            if not thumb_url and isinstance(info.get("thumbnails"), list) and info["thumbnails"]:
                thumb_url = info["thumbnails"][-1].get("url") or ""
            return title, thumb_url

    title, thumb_url = run_ydl_with_cookie_fallback(opts, _run_mp3)
    clean = sanitize_title(title)
    if meta_out is not None:
        meta_out["thumbnail_url"] = thumb_url
        meta_out["thumbnail_path"] = _download_thumbnail_file(thumb_url, output_dir, clean) if thumb_url else ""
    src = os.path.join(output_dir, "audio.mp3")
    dst = os.path.join(output_dir, f"{clean}.mp3")
    if os.path.exists(src):
        if os.path.exists(dst): os.remove(dst)
        os.rename(src, dst)
        return dst
    return src


def extract_clip_segment(
    source_path: str,
    out_clip: str,
    start_sec: float,
    end_sec: float,
    ratio: str = "16:9",
    cancel_event: Optional[threading.Event] = None,
) -> str:
    if ratio in ("9:16", "916"):
        vf = "crop=ih*9/16:ih,scale=1080:1920,setsar=1"
    elif ratio in ("3:4", "34"):
        vf = "crop=ih*3/4:ih,scale=810:1080,setsar=1"
    elif ratio in ("1:1", "11"):
        vf = "crop=min(iw\\,ih):min(iw\\,ih),scale=1080:1080,setsar=1"
    elif ratio in ("original", "source"):
        vf = ""
    else:
        vf = "scale=1920:1080"

    dur = max(0.5, end_sec - start_sec)
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-ss", f"{start_sec:.3f}",
        "-t", f"{dur:.3f}",
        "-i", source_path,
    ]
    if vf:
        cmd.extend(["-vf", vf])
    cmd.extend([
        *_get_encoder_flags(),
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        out_clip,
    ])
    _run_ffmpeg(cmd, timeout_sec=dur * 4 + 120, cancel_event=cancel_event)
    return out_clip


def _probe_source_height(input_path: str) -> Optional[int]:
    """Return video height in pixels via ffprobe, or None when unavailable."""
    if not input_path or not os.path.exists(input_path):
        return None
    try:
        proc = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=height",
                "-of", "csv=p=0",
                input_path,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0:
            for line in (proc.stdout or "").splitlines():
                line = line.strip()
                if line.isdigit():
                    val = int(line)
                    if val > 0:
                        return val
    except Exception:
        pass
    return None


def _parse_ffprobe_rate(raw: Any) -> Optional[float]:
    text = str(raw or "").strip()
    if not text or text in ("0/0", "N/A"):
        return None
    try:
        if "/" in text:
            num_s, den_s = text.split("/", 1)
            num, den = float(num_s), float(den_s)
            if den <= 0 or num <= 0:
                return None
            val = num / den
        else:
            val = float(text)
        return round(val, 3) if 1.0 <= val <= 240.0 else None
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _probe_source_fps(input_path: str) -> Optional[float]:
    """Return video frame rate via ffprobe, or None when unavailable."""
    if not input_path or not os.path.exists(input_path):
        return None
    try:
        proc = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=avg_frame_rate,r_frame_rate",
                "-of", "json",
                input_path,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0 and proc.stdout:
            data = json.loads(proc.stdout)
            streams = data.get("streams") or []
            if streams:
                avg_r = _parse_ffprobe_rate(streams[0].get("avg_frame_rate"))
                if avg_r is not None:
                    return avg_r
                return _parse_ffprobe_rate(streams[0].get("r_frame_rate"))
    except Exception:
        pass
    return None


def _evaluate_video_reencode(
    input_path: str, ratio: str = "original", fps: str = "auto"
) -> Tuple[bool, Optional[float], Optional[str]]:
    """Decide whether FFmpeg re-encoding is needed (aspect ratio crop only; native FPS is preserved)."""
    ratio_changed = ratio not in ("original", "source", "", None)
    return ratio_changed, None, None


def format_video_target(input_path: str, ratio: str = "original", fps: str = "auto", cancel_event: Optional[threading.Event] = None) -> str:
    """
    Format full video to target aspect ratio (original, 9:16, 3:4, 1:1) while preserving native source FPS.
    Skips re-encoding completely when aspect ratio is Original.
    """
    needs_reencode, _, _ = _evaluate_video_reencode(input_path, ratio=ratio, fps=fps)
    if not needs_reencode:
        return input_path

    base_dir = os.path.dirname(input_path)
    base_name, _ = os.path.splitext(os.path.basename(input_path))
    ratio_tag = ratio.replace(":", "x") if ratio != "original" else ""
    suffix = f"_{ratio_tag}" if ratio_tag else "_formatted"
    out_path = os.path.join(base_dir, f"{base_name}{suffix}.mp4")

    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", input_path]

    vf_filters = []
    if ratio in ("9:16", "916", "3:4", "34", "1:1", "11"):
        src_h = _probe_source_height(input_path)
        upscale_ok = src_h is None or src_h >= 1080
        if ratio in ("9:16", "916"):
            vf_filters.append(
                "crop=ih*9/16:ih,scale=1080:1920,setsar=1" if upscale_ok else "crop=trunc(ih*9/16/2)*2:trunc(ih/2)*2,setsar=1"
            )
        elif ratio in ("3:4", "34"):
            vf_filters.append(
                "crop=ih*3/4:ih,scale=810:1080,setsar=1" if upscale_ok else "crop=trunc(ih*3/4/2)*2:trunc(ih/2)*2,setsar=1"
            )
        elif ratio in ("1:1", "11"):
            vf_filters.append(
                "crop=min(iw\\,ih):min(iw\\,ih),scale=1080:1080,setsar=1"
                if upscale_ok
                else "crop=trunc(min(iw\\,ih)/2)*2:trunc(min(iw\\,ih)/2)*2,setsar=1"
            )

    if vf_filters:
        cmd.extend(["-vf", ",".join(vf_filters)])

    cmd.extend([
        *_get_encoder_flags(),
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        "-pix_fmt", "yuv420p",
        out_path
    ])

    _run_ffmpeg(cmd, timeout_sec=7200, cancel_event=cancel_event)
    return out_path


# Request models
class InfoRequest(BaseModel):
    url: str


ALLOWED_LOCAL_VIDEO_EXTS = frozenset({".mp4", ".mov", ".mkv", ".webm"})
MAX_LOCAL_VIDEO_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB
_LOCAL_VIDEO_ACTIONS = frozenset({"type_yt_ai_clip", "ai_clip", "type_yt_video", "type_yt_clip", "manual_clip"})


def _uploads_root() -> str:
    return os.path.join(OUTPUT_DIR, "_uploads")


def _safe_local_upload_path(upload_id: str) -> str:
    """Resolve and verify an uploaded video path inside OUTPUT_DIR/_uploads/<upload_id>."""
    uid = (upload_id or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{8,32}", uid):
        raise ValueError("Invalid uploaded video ID.")
    root = _uploads_root()
    folder = _safe_join(root, uid)
    if not os.path.isdir(folder) or not _path_is_inside(folder, [root]):
        raise ValueError("Uploaded video was not found or has expired. Upload the file again.")
    for name in sorted(os.listdir(folder)):
        ext = os.path.splitext(name)[1].lower()
        if ext in ALLOWED_LOCAL_VIDEO_EXTS:
            cand = os.path.join(folder, name)
            if os.path.isfile(cand) and _path_is_inside(cand, [folder]):
                return cand
    raise ValueError("Uploaded video file is missing. Upload the file again.")


def _probe_local_video_meta(path: str) -> Dict[str, Any]:
    """Verify at least one video stream exists and extract duration/dimensions via ffprobe."""
    ensure_ffmpeg()
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-show_entries",
            "format=duration",
            "-of",
            "json",
            path,
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if proc.returncode != 0:
        raise ValueError("Uploaded file is not a readable video.")
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError("Uploaded file is not a readable video.") from exc
    streams = data.get("streams") or []
    if not streams:
        raise ValueError("Uploaded file contains no video stream.")
    fmt = data.get("format") or {}
    try:
        duration = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    width = int(streams[0].get("width") or 0)
    height = int(streams[0].get("height") or 0)
    if width <= 0 or height <= 0:
        raise ValueError("Uploaded file has invalid video dimensions.")
    return {"duration": duration, "width": width, "height": height}


class ProcessRequest(BaseModel):
    url: str = ""
    local_video_id: Optional[str] = None
    action: Literal[
        "type_yt_ai_clip", "type_yt_video", "type_yt_short", "type_yt_mp3",
        "type_ig_reels", "ig_reels", "type_ig_mp3", "type_tt_video", "tt_video",
        "type_tt_mp3", "type_yt_clip", "ai_clip", "mp3", "manual_clip",
        "type_kick_video", "type_kick_mp3",
    ]
    num_clips: int = Field(5, ge=1, le=15)
    clip_duration_mode: Literal["auto", "custom"] = "auto"
    min_clip_sec: int = Field(20, ge=15, le=85)
    max_clip_sec: int = Field(70, ge=20, le=90)
    aspect_ratio: str = "9:16"
    use_face_detect: bool = False
    framing_mode: Literal["auto", "dual_face", "gaming"] = "auto"
    fast_mode: bool = True
    zero_api: bool = False
    burn_captions: bool = False
    focus_prompt: Optional[str] = None
    compile_mode: bool = False
    hook_5s: bool = False
    quality: str = "1080"
    fps: Optional[str] = "auto"
    clip_language: Optional[str] = None
    start_time: str = "00:00"
    end_time: str = "00:30"
    segments: Optional[List[Dict[str, str]]] = Field(default=None, max_length=20)
    workspace_name: Optional[str] = None
    workspace_mode: Optional[Literal["new", "existing"]] = None

    @field_validator("aspect_ratio")
    @classmethod
    def _check_ratio(cls, value: str) -> str:
        cleaned = str(value or "").strip()
        if cleaned not in ("original", "16:9", "9:16", "3:4", "1:1"):
            raise ValueError("Unsupported aspect ratio")
        return cleaned

    @field_validator("quality")
    @classmethod
    def _check_quality(cls, value: str) -> str:
        cleaned = str(value or "").strip()
        return cleaned if cleaned in ("1080", "720") else "1080"

    @field_validator("fps")
    @classmethod
    def _check_fps(cls, value: Optional[str]) -> str:
        # Native highest FPS is always preserved automatically (manual FPS toggle removed).
        return "auto"

    @field_validator("clip_language")
    @classmethod
    def _check_clip_language(cls, value: Optional[str]) -> Optional[str]:
        if value is None or not str(value).strip():
            return None
        normalized = normalize_clip_language(value)
        if not normalized:
            raise ValueError("Unsupported clip language; use 'id' or 'en'")
        return normalized

    @field_validator("workspace_name")
    @classmethod
    def _check_workspace(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = " ".join(str(value).split()).strip()
        return cleaned[:80] or None

    @field_validator("focus_prompt")
    @classmethod
    def _check_focus_prompt(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = " ".join(str(value).split()).strip()
        return cleaned[:240] or None

    @model_validator(mode="after")
    def _normalize_face_detect(self) -> "ProcessRequest":
        if self.aspect_ratio in ("16:9", "original"):
            self.use_face_detect = False
            self.framing_mode = "auto"
        elif self.framing_mode in ("dual_face", "gaming"):
            self.use_face_detect = True
        if self.clip_duration_mode == "auto":
            self.min_clip_sec = 20
            self.max_clip_sec = 70
        elif self.max_clip_sec < self.min_clip_sec + 5:
            raise ValueError("Max clip duration must be at least 5 seconds greater than min clip duration.")
        return self


class RenameProjectRequest(BaseModel):
    new_name: str
    title_only: bool = False

    @field_validator("new_name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        cleaned = " ".join(str(value or "").split()).strip()
        if not cleaned:
            raise ValueError("Name cannot be empty")
        return cleaned[:80]


class OpenFileRequest(BaseModel):
    file_path: str


def _html_headers() -> Dict[str, str]:
    """Headers for the two HTML pages. The CSP allows the pinned CDNs the UI uses."""
    return {
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' 'unsafe-eval' "
            "https://cdn.tailwindcss.com https://unpkg.com https://cdn.jsdelivr.net; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdn.jsdelivr.net; "
            "font-src 'self' data: https://fonts.gstatic.com; "
            "img-src 'self' data: blob: https:; "
            "media-src 'self' blob: https:; "
            "connect-src 'self' https:; "
            "frame-ancestors 'none'"
        ),
    }


def _asset_version() -> str:
    """Changes whenever a UI file changes, so browsers never pair new HTML with cached JS."""
    ui_dir = os.path.join(ASSETS_DIR, "ui")
    try:
        return str(int(max(os.path.getmtime(os.path.join(ui_dir, n)) for n in os.listdir(ui_dir))))
    except (OSError, ValueError):
        return "0"


@app.get("/", response_class=HTMLResponse)
async def index():
    html_path = os.path.join(TEMPLATES_DIR, "index.html")
    if os.path.exists(html_path):
        with open(html_path, "r", encoding="utf-8") as f:
            content = f.read().replace("{{ASSET_VERSION}}", _asset_version())
        return HTMLResponse(content=content, headers=_html_headers())
    return HTMLResponse("<h1>Templates not found.</h1>", status_code=404)


@app.get("/guide")
async def guide_page():
    # The guide lives in a tab of the main page; this keeps old links working.
    return RedirectResponse("/#guide")



_TIKTOK_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def _extract_meta_content(page_html: str, prop: str) -> Optional[str]:
    for pat in (
        rf'<meta[^>]+(?:property|name)=["\']{re.escape(prop)}["\'][^>]+content=["\']([^"\']+)["\']',
        rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']{re.escape(prop)}["\']',
    ):
        m = re.search(pat, page_html, re.IGNORECASE)
        if m:
            val = html.unescape(m.group(1)).strip()
            if val:
                return val
    return None


def _resolve_safe_redirect(url: str, headers: Dict[str, str], max_hops: int = 5) -> str:
    """Follow HTTP redirects manually, validating every hop against SSRF rules before connecting."""
    current = url
    for _ in range(max_hops):
        if external_url_problem(current) is not None:
            return url
        r = requests.get(
            current,
            headers=headers,
            timeout=4.0,
            allow_redirects=False,
            stream=True,
            proxies=requests_proxies(),
        )
        try:
            status = getattr(r, "status_code", None)
            if status in (301, 302, 303, 307, 308):
                raw_headers = getattr(r, "headers", None)
                loc = raw_headers.get("location") if hasattr(raw_headers, "get") else None
                if not isinstance(loc, str) or not loc.strip():
                    return current
                next_url = urllib.parse.urljoin(current, loc.strip())
                if external_url_problem(next_url) is not None:
                    return current
                current = next_url
                continue
            final_url = getattr(r, "url", None)
            if isinstance(final_url, str) and final_url.strip() and external_url_problem(final_url.strip()) is None:
                return final_url.strip()
            return current
        finally:
            r.close()
    return current


def _fetch_tiktok_preview(url: str):
    """Resolve TikTok shortlinks safely and gather fast metadata via oEmbed / HTML meta tags."""
    resolved_url = url
    t, d, th, ch = None, 0, None, None
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    is_shortlink = host in ("vt.tiktok.com", "vm.tiktok.com") or "/t/" in (parsed.path or "")

    if is_shortlink:
        try:
            resolved_url = _resolve_safe_redirect(url, _TIKTOK_BROWSER_HEADERS)
        except Exception:
            pass

    clean_url = resolved_url.split("?", 1)[0] if ("/video/" in resolved_url or "/photo/" in resolved_url) else resolved_url
    for candidate in dict.fromkeys((clean_url, resolved_url)):
        try:
            r = requests.get(
                f"https://www.tiktok.com/oembed?url={requests.utils.quote(candidate, safe='')}",
                headers=_TIKTOK_BROWSER_HEADERS,
                timeout=3.5,
                proxies=requests_proxies(),
            )
            if r.status_code == 200:
                odata = r.json()
                if isinstance(odata, dict) and odata.get("title"):
                    t = str(odata["title"]).strip()
                    ch = str(odata.get("author_name") or "TikTok").strip()
                    th = odata.get("thumbnail_url") or th
                    break
        except Exception:
            pass

    if not t and external_url_problem(clean_url) is None:
        try:
            r = requests.get(clean_url, headers=_TIKTOK_BROWSER_HEADERS, timeout=4.0, allow_redirects=False, proxies=requests_proxies())
            if r.status_code == 200:
                page_html = r.text[:250_000]
                t = _extract_meta_content(page_html, "og:title") or _extract_meta_content(page_html, "twitter:title")
                if t and t.lower() in ("tiktok", "tiktok - make your day"):
                    t = _extract_meta_content(page_html, "description") or _extract_meta_content(page_html, "og:description")
                th = th or _extract_meta_content(page_html, "og:image") or _extract_meta_content(page_html, "twitter:image")
                m_dur = re.search(r'"duration"\s*:\s*(\d{1,5})', page_html)
                if m_dur:
                    d = int(m_dur.group(1))
                m_author = re.search(r'"nickname"\s*:\s*"([^"]+)"', page_html)
                if m_author:
                    ch = ch or m_author.group(1)
        except Exception:
            pass

    return resolved_url, t, d, th, ch


@app.post("/api/info")
async def api_info(req: InfoRequest):
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="URL is required")
    problem = external_url_problem(url)
    if problem:
        raise HTTPException(status_code=400, detail=problem)

    platform = detect_platform(url)
    resolved_url = url
    fast_title = None
    fast_thumb = None
    fast_duration = 0
    fast_channel = None

    # 1. Fast path: YouTube Innertube + oEmbed (sub-second to ~1.3s)
    if platform == "youtube":
        yt_m = re.search(r'(?:youtu\.be\/|youtube\.com\/(?:shorts\/|watch\?v=|embed\/|v\/|live\/))([a-zA-Z0-9_-]{11})', url)
        if yt_m:
            vid_id = yt_m.group(1)
            fast_thumb = f"https://i.ytimg.com/vi/{vid_id}/maxresdefault.jpg"

            def _fetch_yt_fast():
                t, d, th, ch = None, 0, None, None
                # Method A: Innertube player API (gets accurate lengthSeconds + full title + author)
                try:
                    payload = {
                        "context": {
                            "client": {
                                "clientName": "WEB",
                                "clientVersion": "2.20240101.00.00"
                            }
                        },
                        "videoId": vid_id
                    }
                    r = requests.post(
                        "https://www.youtube.com/youtubei/v1/player",
                        json=payload,
                        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
                        timeout=3.0,
                        proxies=requests_proxies(),
                    )
                    if r.status_code == 200:
                        vd = r.json().get("videoDetails", {})
                        t = vd.get("title")
                        d = int(vd.get("lengthSeconds") or 0)
                        ch = vd.get("author")
                        thumbs = vd.get("thumbnail", {}).get("thumbnails", [])
                        if thumbs:
                            th = thumbs[-1].get("url")
                except Exception:
                    pass

                # Method B: oEmbed fallback for title/thumb/author if Innertube didn't get title
                if not t or not ch:
                    try:
                        r = requests.get(
                            f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={vid_id}&format=json",
                            timeout=2.0,
                            proxies=requests_proxies(),
                        )
                        if r.status_code == 200:
                            odata = r.json()
                            t = t or odata.get("title")
                            ch = ch or odata.get("author_name")
                            if odata.get("thumbnail_url"):
                                th = th or odata["thumbnail_url"]
                    except Exception:
                        pass

                # Method C: Watch page HTML regex fallback for lengthSeconds if d == 0
                if d == 0:
                    try:
                        r = requests.get(
                            f"https://www.youtube.com/watch?v={vid_id}",
                            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
                            timeout=2.5,
                            proxies=requests_proxies(),
                        )
                        if r.status_code == 200:
                            m_len = re.search(r'\"lengthSeconds\":\"(\d+)\"', r.text)
                            if m_len:
                                d = int(m_len.group(1))
                            if not t:
                                m_title = re.search(r'\"title\":\"([^\"]+)\"', r.text)
                                if m_title:
                                    t = m_title.group(1)
                            if not ch:
                                m_author = re.search(r'\"author\":\"([^\"]+)\"', r.text)
                                if m_author:
                                    ch = m_author.group(1)
                    except Exception:
                        pass

                return t, d, th, ch

            fast_title, fast_duration, yt_thumb, fast_channel = await asyncio.to_thread(_fetch_yt_fast)
            if yt_thumb:
                fast_thumb = yt_thumb

            # If fast path succeeded with both title and duration, return immediately!
            if fast_title and fast_duration > 0:
                return {
                    "title": fast_title,
                    "duration": fast_duration,
                    "thumbnail": fast_thumb,
                    "platform": platform,
                    "channel": fast_channel or "YouTube",
                }

    elif platform == "tiktok":
        try:
            resolved_url, fast_title, tt_dur, tt_thumb, fast_channel = await asyncio.to_thread(_fetch_tiktok_preview, url)
            if tt_dur > 0:
                fast_duration = tt_dur
            if tt_thumb:
                fast_thumb = tt_thumb
        except Exception:
            pass

    # 2. Extract full info with yt-dlp asynchronously if duration is still missing
    def _extract_ydl():
        opts = get_ytdl_base_opts({"skip_download": True, "noplaylist": True})
        opts["socket_timeout"] = 10 if platform in ("tiktok", "instagram", "kick") else 6
        if platform == "tiktok":
            opts["http_headers"] = _TIKTOK_BROWSER_HEADERS

        def _fetch(cur_opts):
            with create_youtube_dl(cur_opts) as ydl:
                return ydl.extract_info(resolved_url, download=False)

        return run_ydl_with_cookie_fallback(opts, _fetch)

    try:
        ydl_task = asyncio.to_thread(_extract_ydl)
        timeout_sec = {"tiktok": 12.0, "instagram": 12.0, "kick": 20.0}.get(platform, 8.0)
        info = await asyncio.wait_for(ydl_task, timeout=timeout_sec)
        dur = info.get("duration") or fast_duration or 0
        default_channel = {"tiktok": "TikTok", "instagram": "Instagram", "kick": "Kick"}.get(platform, "YouTube")
        return {
            "title": info.get("title") or fast_title or "Video",
            "duration": dur,
            "thumbnail": info.get("thumbnail") or fast_thumb,
            "platform": platform,
            "channel": info.get("channel") or info.get("uploader") or fast_channel or default_channel,
        }
    except Exception as e:
        if fast_title:
            default_channel = {"tiktok": "TikTok", "instagram": "Instagram", "kick": "Kick"}.get(platform, "YouTube")
            return {
                "title": fast_title,
                "duration": fast_duration,
                "thumbnail": fast_thumb,
                "platform": platform,
                "channel": fast_channel or default_channel,
            }
        detail = str(e)
        lowered = detail.lower()
        if platform in ("instagram", "tiktok") and (
            "empty media response" in lowered or "login" in lowered or "cookies" in lowered
        ):
            # Instagram/TikTok links are short-lived; an empty response usually means
            # the signed URL expired, not that the app is broken.
            warning = (
                "This link cannot be read anymore. Instagram and TikTok links expire, "
                "so copy a fresh link from the app and try again."
            )
        else:
            warning = friendly_error_message(e)
        return {
            "title": "Media Item",
            "duration": fast_duration,
            "thumbnail": fast_thumb,
            "platform": platform,
            "warning": warning
        }


def _is_definitive_no_transcript_error(exc: Exception) -> bool:
    """Return True only when YouTube explicitly says a video has no transcripts."""
    return type(exc).__name__ in ("TranscriptsDisabled", "NoTranscriptFound")


def _ytdlp_has_subtitles(url: str) -> Optional[bool]:
    """Fast subtitle-availability fallback via yt-dlp without solving JS challenges.

    Returns ``True``/``False`` when YouTube answers cleanly, or ``None`` if the
    fallback lookup itself fails or times out.
    """
    try:
        opts = get_ytdl_base_opts({
            "skip_download": True,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "ignore_no_formats_error": True,
            "socket_timeout": 5,
            "extractor_args": {"youtube": {"player_skip": ["js"]}},
        })
        def _fetch_subs(cur_opts):
            with create_youtube_dl(cur_opts) as ydl:
                return ydl.extract_info(url, download=False)

        info = run_ydl_with_cookie_fallback(opts, _fetch_subs)
        if not isinstance(info, dict):
            return None
        return bool(info.get("subtitles") or info.get("automatic_captions"))
    except Exception:
        return None


@app.get("/api/check-transcript")
async def api_check_transcript(url: str = Query(...)):
    """Check if YouTube video has native transcript/subtitles cleanly."""
    if not url:
        raise HTTPException(status_code=400, detail="URL is required")
    problem = external_url_problem(url)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    try:
        from .clipper.downloader import _extract_youtube_video_id
        vid = _extract_youtube_video_id(url)
        if not vid:
            return {"has_transcript": True, "provider": transcribe_provider_label()}

        def _check_api():
            try:
                from youtube_transcript_api import YouTubeTranscriptApi
                api = YouTubeTranscriptApi(**caption_api_options())
                t_list = api.list(vid)
                has_any = len(list(t_list)) > 0
                return (
                    has_any,
                    has_any,
                    "Official YouTube transcript is available"
                    if has_any
                    else "No official transcript is available; using AI speech-to-text",
                )
            except Exception as exc:
                if _is_definitive_no_transcript_error(exc):
                    return (
                        False,
                        False,
                        "No official transcript is available; using AI speech-to-text",
                    )
                # Rate-limits / IP blocks / transient errors must not pretend subtitles
                # don't exist; fall back to yt-dlp metadata (with cookies.txt) first.
                yt_has = _ytdlp_has_subtitles(url)
                if yt_has is False:
                    return (
                        False,
                        False,
                        "No official transcript is available; using AI speech-to-text",
                    )
                if yt_has is True:
                    return True, True, "Official YouTube transcript is available"
                return (
                    True,
                    False,
                    "Could not verify subtitles in advance; checking during job",
                )

        has_t, confirmed, note = await asyncio.wait_for(
            asyncio.to_thread(_check_api),
            timeout=6.0,
        )
        return {
            "has_transcript": has_t,
            "provider": "YouTube Subtitle Scraper" if confirmed else transcribe_provider_label(),
            "note": note,
        }
    except Exception:
        return {"has_transcript": True, "provider": transcribe_provider_label()}


def _save_single_media_to_vault(
    file_path: str,
    category_key: str,
    action: str,
    platform: str,
    prefix: str = "",
    custom_title: Optional[str] = None,
    extra_meta: Optional[Dict] = None,
) -> Optional[Dict]:
    if not file_path or not os.path.exists(file_path):
        raise FileNotFoundError(f"Media file is missing: {file_path}")
    try:
        target_vault_dir = get_category_folder(category_key)
        filename = os.path.basename(file_path)
        title_clean, ext = os.path.splitext(filename)
        vault_filename = format_media_filename(
            custom_title or title_clean,
            ext,
            prefix=prefix,
        )
        vault_file_path = os.path.join(target_vault_dir, vault_filename)
        # Defence in depth: a crafted prefix must never escape the category folder.
        if os.path.dirname(os.path.abspath(vault_file_path)) != os.path.abspath(target_vault_dir):
            raise ValueError("Refusing to write outside the Media Vault category folder")
        if os.path.abspath(file_path) != os.path.abspath(vault_file_path):
            shutil.copy2(file_path, vault_file_path)

        storage_root_path = get_storage_root()
        rel = os.path.relpath(vault_file_path, storage_root_path).replace("\\", "/")
        cat_folder = CATEGORY_MAP.get(category_key, category_key)

        vault_item = {
            "id": f"{platform[:2]}_{uuid.uuid4().hex[:8]}",
            "title": custom_title or title_clean,
            "filename": vault_filename,
            "file_path": os.path.abspath(vault_file_path),
            "url": f"/media-vault/{rel}",
            "platform": platform,
            "category": cat_folder,
            "action": action,
            "file_size": os.path.getsize(vault_file_path),
        }
        if extra_meta:
            vault_item.update(extra_meta)

        save_media_metadata(target_vault_dir, vault_item)
        return vault_item
    except Exception as e:
        print(f"[Vault Error] {e}", flush=True)
        raise


WORKSPACE_BUCKET_LABELS = {
    "ai_clip": "AI Clipper",
    "yt_video": "YouTube Full Video",
    "yt_trim": "Video Trimmer",
    "audio_mp3": "Audio MP3",
    "ig_reels": "Instagram Reels",
    "tt_video": "TikTok Video",
    "kick_video": "Kick Video",
}


def get_action_workspace_bucket(action: Optional[str], platform: Optional[str] = None) -> str:
    """Map a job action string to its strict workspace type bucket."""
    act = str(action or "").strip().lower()
    plat = str(platform or "").strip().lower()
    if "ai_clip" in act:
        return "ai_clip"
    if "mp3" in act or act in ("audio_mp3", "youtube_audio") or "audio" in plat:
        return "audio_mp3"
    if act in ("type_yt_clip", "manual_clip", "clip") or "trim" in act:
        return "yt_trim"
    if "ig_reels" in act or act == "instagram_video" or "instagram" in plat:
        return "ig_reels"
    if "tt_video" in act or act == "tiktok_video" or "tiktok" in plat:
        return "tt_video"
    if "kick" in act or "kick" in plat:
        return "kick_video"
    return "yt_video"


def get_project_workspace_bucket(proj: Optional[Dict[str, Any]]) -> str:
    """Infer the strict workspace type bucket for an existing vault project."""
    if not isinstance(proj, dict):
        return "yt_video"
    act = str(proj.get("action") or "").strip().lower()
    cat = str(proj.get("category") or "").strip().lower()
    plat = str(proj.get("platform") or "").strip().lower()
    if "ai_clip" in act or "01-ai-clips" in cat:
        return "ai_clip"
    files = [f for f in (proj.get("files") or []) if isinstance(f, dict)]
    all_audio = bool(files) and all(
        str(f.get("type") or "").strip().lower() == "audio"
        or str(f.get("filename") or "").strip().lower().endswith(".mp3")
        for f in files
    )
    if "mp3" in act or "audio" in cat or "audio" in plat or all_audio:
        return "audio_mp3"
    if act in ("type_yt_clip", "manual_clip", "clip") or "trim" in act or "trim" in cat:
        return "yt_trim"
    if "ig_reels" in act or "instagram" in plat or "instagram" in cat or "reels" in cat:
        return "ig_reels"
    if "tt_video" in act or "tiktok" in plat or "tiktok" in cat:
        return "tt_video"
    if "kick" in act or "kick" in plat or "kick" in cat:
        return "kick_video"
    return "yt_video"


def validate_workspace_assignment(
    action: str,
    workspace_name: Optional[str],
    workspace_mode: Optional[str] = None,
    existing_projects: Optional[List[Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """Enforce strict workspace type isolation and AI Clipper new-workspace-only rules.

    Returns the compatible existing project when merging into a same-type workspace,
    or None when creating a new workspace. Raises ValueError on policy violation.
    """
    ws_name = (workspace_name or "Workspace 01").strip()
    mode = str(workspace_mode or "").strip().lower()
    req_bucket = get_action_workspace_bucket(action)
    req_label = WORKSPACE_BUCKET_LABELS.get(req_bucket, req_bucket)

    projects = existing_projects if existing_projects is not None else list_vault_projects()
    matched = next(
        (
            p for p in projects
            if isinstance(p, dict)
            and not p.get("virtual")
            and (p.get("workspace_name") or "").strip().lower() == ws_name.lower()
        ),
        None,
    )

    if req_bucket == "ai_clip":
        if mode == "existing":
            raise ValueError("AI Clipper cannot merge into an existing workspace. Create a new workspace instead.")
        if matched is not None:
            raise ValueError(
                f'Workspace "{ws_name}" already exists. AI Clipper always requires a new workspace name.'
            )
        return None

    if matched is None:
        if mode == "existing":
            raise ValueError(f'Selected workspace "{ws_name}" was not found.')
        return None

    existing_bucket = get_project_workspace_bucket(matched)
    existing_label = WORKSPACE_BUCKET_LABELS.get(existing_bucket, existing_bucket)
    article = "an" if existing_label[:1].lower() in "aeiou" else "a"
    if existing_bucket == "ai_clip":
        raise ValueError(
            f'Workspace "{ws_name}" is an AI Clipper workspace and cannot be merged with {req_label}.'
        )
    if existing_bucket != req_bucket:
        raise ValueError(
            f'Workspace "{ws_name}" is {article} {existing_label} workspace and cannot accept {req_label} files.'
        )
    return matched


def _save_project_to_vault(
    workspace_name: str,
    action: str,
    platform: str,
    source_title: str,
    files_to_save: List[Dict[str, Any]],
    source_url: Optional[str] = None,
    channel: Optional[str] = None,
    transcribe_provider: Optional[str] = None,
    aspect_ratio: Optional[str] = None,
    transcript: Optional[Dict[str, Any]] = None,
    scoring_mode: Optional[str] = None,
    download_mode: Optional[str] = None,
    framing_mode: Optional[str] = None,
    hook_5s: Optional[bool] = None,
    burn_captions: Optional[bool] = None,
) -> Optional[Dict[str, Any]]:
    """
    Save all generated media files for a workspace into its dedicated folder,
    and persist project metadata with file list in meta.json.
    Only merges into an existing workspace when both share the exact same type bucket
    (and never merges AI Clipper runs into existing workspaces).
    """
    if not files_to_save:
        return None
    try:
        ws_name = (workspace_name or "Workspace 01").strip()

        # Check existing projects and enforce strict type isolation & AI Clipper new-only rule
        all_existing_projects = list_vault_projects()
        matched_proj = validate_workspace_assignment(
            action=action,
            workspace_name=ws_name,
            existing_projects=all_existing_projects,
        )

        if matched_proj and matched_proj.get("folder_path") and os.path.exists(matched_proj.get("folder_path")):
            target_vault_dir = matched_proj["folder_path"]
        else:
            target_vault_dir = get_workspace_folder(action, ws_name)
            # Avoid silently colliding on disk when two distinct workspace names sanitize to the same folder
            if matched_proj is None and os.path.exists(os.path.join(target_vault_dir, "meta.json")):
                target_vault_dir = get_workspace_folder(action, f"{ws_name}_{uuid.uuid4().hex[:6]}")

        storage_root_path = get_storage_root()
        # folder_path comes from meta.json, which may be stale or edited by hand.
        if not _path_is_inside(target_vault_dir, [storage_root_path]):
            raise ValueError("Workspace folder is outside the Media Vault")

        saved_files = []
        for item in files_to_save:
            src_path = item.get("file_path")
            if src_path and os.path.exists(src_path):
                fname = os.path.basename(src_path)
                dst_path = os.path.join(target_vault_dir, fname)
                if os.path.abspath(src_path) != os.path.abspath(dst_path):
                    # Never overwrite a different recording that happens to share a name
                    # (AI clips are always short_00.mp4 ...), and never let a second run
                    # leave the first run's metadata attached to new bytes.
                    if os.path.exists(dst_path) and os.path.getsize(dst_path) != os.path.getsize(src_path):
                        stem, suffix = os.path.splitext(fname)
                        fname = f"{stem}_{uuid.uuid4().hex[:6]}{suffix}"
                        dst_path = os.path.join(target_vault_dir, fname)
                    shutil.copy2(src_path, dst_path)
                    # Preserve per-clip subtitle sidecars (.srt and .words.json) for hook_5s / multi-segment clips
                    src_stem = os.path.splitext(src_path)[0]
                    dst_stem = os.path.splitext(dst_path)[0]
                    for side_ext in (".srt", ".words.json"):
                        src_side = f"{src_stem}{side_ext}"
                        if os.path.isfile(src_side):
                            try:
                                shutil.copy2(src_side, f"{dst_stem}{side_ext}")
                            except OSError:
                                pass
                rel = os.path.relpath(dst_path, storage_root_path).replace("\\", "/")
                rel_url = urllib.parse.quote(rel, safe="/")
                is_zero_api_item = (
                    item.get("clip_mode") == "zero_api"
                    or (scoring_mode == "local" and item.get("score") is None and not str(item.get("title") or "").strip())
                )
                resolved_title = "" if is_zero_api_item else (item.get("title") or fname)
                file_record = {
                    "id": item.get("id") or f"f_{uuid.uuid4().hex[:8]}",
                    "title": resolved_title,
                    "filename": fname,
                    "file_path": os.path.abspath(dst_path),
                    "url": f"/media-vault/{rel_url}",
                    "file_size": os.path.getsize(dst_path),
                    "type": item.get("type", "video"),
                    "platform": platform,
                    "action": action,
                }
                if is_zero_api_item:
                    file_record["clip_mode"] = "zero_api"
                    file_record["score"] = None
                    file_record["caption"] = ""
                    if isinstance(item.get("signal_tags"), list):
                        file_record["signal_tags"] = [str(t) for t in item["signal_tags"] if str(t).strip()]
                for extra_k in [
                    "score", "caption", "start_time", "end_time", "quality",
                    "aspect_ratio", "thumbnail", "burned_captions", "hook_5s", "cue_spans",
                    "clip_mode", "signal_tags",
                ]:
                    if is_zero_api_item and extra_k in ("score", "caption"):
                        continue
                    if extra_k in item and item[extra_k] not in (None, ""):
                        file_record[extra_k] = item[extra_k]

                thumb_src = item.get("thumbnail_path")
                if thumb_src and os.path.isfile(thumb_src):
                    covers_dir = os.path.join(target_vault_dir, "covers")
                    os.makedirs(covers_dir, exist_ok=True)
                    cover_fname = os.path.basename(thumb_src)
                    cover_dst = os.path.join(covers_dir, cover_fname)
                    if os.path.abspath(thumb_src) != os.path.abspath(cover_dst):
                        if os.path.exists(cover_dst) and os.path.getsize(cover_dst) != os.path.getsize(thumb_src):
                            c_stem, c_ext = os.path.splitext(cover_fname)
                            cover_fname = f"{c_stem}_{uuid.uuid4().hex[:6]}{c_ext}"
                            cover_dst = os.path.join(covers_dir, cover_fname)
                        shutil.copy2(thumb_src, cover_dst)
                    cover_rel = os.path.relpath(cover_dst, storage_root_path).replace("\\", "/")
                    cover_rel_url = urllib.parse.quote(cover_rel, safe="/")
                    file_record["thumbnail"] = f"/media-vault/{cover_rel_url}"
                    file_record["thumbnail_path"] = os.path.abspath(cover_dst)

                saved_files.append(file_record)

        if not saved_files:
            return None

        # Preserve full-video transcript .srt (and word-level sidecar when available) so Studio always has synced subtitles
        if action in ("type_yt_ai_clip", "ai_clip"):
            try:
                vault_srt = os.path.join(target_vault_dir, "transcript.srt")
                vault_words = os.path.join(target_vault_dir, "transcript.words.json")
                if isinstance(transcript, dict) and transcript.get("segments"):
                    from .clipper.transcriber import _format_srt_timestamp

                    srt_lines: List[str] = []
                    for s_idx, seg in enumerate(transcript["segments"], start=1):
                        st_s = _format_srt_timestamp(float(seg.get("start", 0.0)))
                        en_s = _format_srt_timestamp(float(seg.get("end", 0.0)))
                        txt = str(seg.get("text") or "").strip().replace("\r", "").replace("\n", " ")
                        if txt:
                            srt_lines.extend([str(s_idx), f"{st_s} --> {en_s}", txt, ""])
                    if srt_lines:
                        with open(vault_srt, "w", encoding="utf-8") as sf:
                            sf.write("\n".join(srt_lines))
                    t_words = transcript.get("words")
                    if isinstance(t_words, list) and t_words:
                        with open(vault_words, "w", encoding="utf-8") as wf:
                            json.dump({"words": t_words}, wf, ensure_ascii=False)

                vid_match = studio_service._extract_youtube_id(source_url) if source_url else None
                if vid_match and os.path.isdir(OUTPUT_DIR):
                    if not os.path.isfile(vault_srt):
                        srt_matches = [
                            os.path.join(OUTPUT_DIR, fn)
                            for fn in os.listdir(OUTPUT_DIR)
                            if vid_match in fn and fn.lower().endswith(".srt") and os.path.isfile(os.path.join(OUTPUT_DIR, fn))
                        ]
                        if srt_matches:
                            srt_matches.sort(key=os.path.getmtime, reverse=True)
                            chosen_srt = srt_matches[0]
                            shutil.copy2(chosen_srt, vault_srt)
                            paired_words = os.path.splitext(chosen_srt)[0] + ".words.json"
                            if not os.path.isfile(vault_words) and os.path.isfile(paired_words):
                                shutil.copy2(paired_words, vault_words)
                    if not os.path.isfile(vault_words):
                        word_matches = [
                            os.path.join(OUTPUT_DIR, fn)
                            for fn in os.listdir(OUTPUT_DIR)
                            if vid_match in fn and fn.lower().endswith(".words.json") and os.path.isfile(os.path.join(OUTPUT_DIR, fn))
                        ]
                        if word_matches:
                            word_matches.sort(key=os.path.getmtime, reverse=True)
                            shutil.copy2(word_matches[0], vault_words)
            except Exception:
                pass

        # Check existing meta.json in target directory to merge
        with get_vault_folder_lock(target_vault_dir):
            existing_meta_path = os.path.join(target_vault_dir, "meta.json")
            existing_record = None
            if os.path.exists(existing_meta_path):
                try:
                    with open(existing_meta_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        if isinstance(data, list):
                            records = [d for d in data if isinstance(d, dict)]
                            existing_record = next(
                                (r for r in records if isinstance(r.get("files"), list)),
                                records[0] if records else None,
                            )
                        elif isinstance(data, dict):
                            existing_record = data
                except Exception:
                    existing_record = None

            if existing_record:
                combined_files = [f for f in existing_record.get("files", []) if isinstance(f, dict)]
                index_by_name = {
                    f.get("filename"): idx for idx, f in enumerate(combined_files) if f.get("filename")
                }
                for sf in saved_files:
                    idx = index_by_name.get(sf.get("filename"))
                    if idx is None:
                        combined_files.append(sf)
                        index_by_name[sf.get("filename")] = len(combined_files) - 1
                    else:
                        # Same file written again: refresh its metadata instead of keeping stale values.
                        combined_files[idx] = sf
                existing_record["files"] = combined_files
                existing_record["updated_at"] = time.time()
                if ws_name:
                    existing_record["workspace_name"] = ws_name
                if not existing_record.get("source_title") and source_title:
                    existing_record["source_title"] = source_title
                if source_url:
                    existing_record["source_url"] = source_url
                if channel:
                    existing_record["channel"] = channel
                if transcribe_provider:
                    existing_record["transcribe_provider"] = transcribe_provider
                if aspect_ratio:
                    existing_record["aspect_ratio"] = aspect_ratio
                if scoring_mode:
                    existing_record["scoring_mode"] = scoring_mode
                if download_mode:
                    existing_record["download_mode"] = download_mode
                if framing_mode:
                    existing_record["framing_mode"] = framing_mode
                if hook_5s is not None:
                    existing_record["hook_5s"] = bool(hook_5s)
                if burn_captions is not None:
                    existing_record["burn_captions"] = bool(burn_captions)
                project_record = existing_record
            else:
                project_record = {
                    "project_id": (matched_proj.get("project_id") if matched_proj else None) or f"proj_{uuid.uuid4().hex[:8]}",
                    "workspace_name": ws_name,
                    "platform": platform,
                    "action": action,
                    "source_title": source_title or ws_name,
                    "source_url": source_url,
                    "channel": channel,
                    "transcribe_provider": transcribe_provider,
                    "aspect_ratio": aspect_ratio or "9:16",
                    "created_at": time.time(),
                    "folder_path": os.path.abspath(target_vault_dir),
                    "files": saved_files,
                }
                if scoring_mode:
                    project_record["scoring_mode"] = scoring_mode
                if download_mode:
                    project_record["download_mode"] = download_mode
                if framing_mode:
                    project_record["framing_mode"] = framing_mode
                if hook_5s is not None:
                    project_record["hook_5s"] = bool(hook_5s)
                if burn_captions is not None:
                    project_record["burn_captions"] = bool(burn_captions)

            save_project_metadata(target_vault_dir, project_record)
        return {**project_record, "_saved_files": saved_files}
    except Exception as e:
        print(f"[Vault Project Save Error] {e}", flush=True)
        raise


def _repoint_results_to_vault(job_id: str, saved_proj: Optional[Dict[str, Any]]) -> bool:
    """Update jobs[job_id]['results'] preview/download URLs to Media Vault so output/<job_id>/ can be purged."""
    if not saved_proj or job_id not in jobs:
        return False
    saved_files = saved_proj.get("_saved_files")
    if not isinstance(saved_files, list) or not saved_files:
        saved_files = saved_proj.get("files") if isinstance(saved_proj.get("files"), list) else []
    results = jobs[job_id].get("results")
    if not isinstance(results, list) or not results or not saved_files:
        return False

    repointed = 0
    for idx, res_item in enumerate(results):
        if not isinstance(res_item, dict):
            continue
        vf = saved_files[idx] if idx < len(saved_files) else None
        if not isinstance(vf, dict):
            continue
        v_path = vf.get("file_path")
        v_url = vf.get("url")
        v_id = vf.get("id")
        if not (v_path and os.path.isfile(v_path) and v_url and v_id):
            continue
        res_item["url"] = v_url
        res_item["filename"] = vf.get("filename") or res_item.get("filename")
        res_item["vault_item_id"] = v_id
        res_item["vault_file_path"] = v_path
        res_item["download_url"] = f"/api/vault/download/{v_id}"
        if isinstance(vf.get("thumbnail"), str) and vf["thumbnail"].startswith("/media-vault/"):
            res_item["thumbnail"] = vf["thumbnail"]
        repointed += 1
    return repointed == len(results) and repointed > 0


def _worker_process(job_id: str, req: ProcessRequest):
    if is_youtube_short_url(req.url) and req.aspect_ratio != "original":
        req = req.model_copy(update={"aspect_ratio": "original"})
    cancel_event = job_cancel_events.get(job_id)

    def _cancelled() -> bool:
        return bool(cancel_event and cancel_event.is_set()) or bool(jobs.get(job_id, {}).get("cancelled"))

    def _set_progress(value: float) -> None:
        """Progress never moves backwards (the old stage table went 50 -> 40 -> 35)."""
        if job_id not in jobs:
            return
        jobs[job_id]["progress"] = max(float(jobs[job_id].get("progress") or 0.0), float(value))

    if _cancelled():
        job_finished.add(job_id)
        return

    job_output_dir = os.path.join(OUTPUT_DIR, job_id)
    os.makedirs(job_output_dir, exist_ok=True)
    vault_saved = False

    url = (req.url or "").strip()
    local_video_path: Optional[str] = None
    if req.local_video_id:
        local_video_path = _safe_local_upload_path(req.local_video_id)
    platform = "local" if local_video_path else detect_platform(url)
    action = req.action
    ws_name = req.workspace_name or "Workspace 01"
    if ws_name == ".." or "/" in ws_name or "\\" in ws_name:
        ws_name = "Workspace 01"

    # A full video that changes aspect ratio definitely needs FFmpeg re-encoding;
    # park the download counter at 70 so the bar does not sit at 100 while ffmpeg works.
    needs_conversion = action in ("type_yt_video", "type_kick_video") and req.aspect_ratio != "original"
    is_audio_mp3 = action in ("type_yt_mp3", "type_ig_mp3", "type_tt_mp3", "type_kick_mp3", "mp3")
    is_video_dl = action in (
        "type_yt_video", "type_yt_short",
        "type_ig_reels", "ig_reels",
        "type_tt_video", "tt_video",
        "type_kick_video",
    )
    finished_pct = (
        70.0 if needs_conversion
        else (85.0 if is_audio_mp3 else (95.0 if is_video_dl else None))
    )
    progress_hook = create_progress_hook(job_id, finished_pct=finished_pct)
    jobs[job_id]["progress"] = 0.0
    jobs[job_id]["download_speed"] = ""
    jobs[job_id]["download_eta"] = ""
    jobs[job_id]["download_frags"] = ""

    try:
        jobs[job_id]["status"] = "processing"

        if action in ("type_yt_ai_clip", "ai_clip"):
            jobs[job_id]["stage"] = "downloading"
            jobs[job_id]["step_progress"] = 0.0
            jobs[job_id]["logs"].append(
                "Reading video metadata..." if req.fast_mode else "Downloading source video..."
            )
            jobs[job_id]["stage_detail"] = (
                "Reading video metadata & heatmap..." if req.fast_mode else "Downloading source video..."
            )

            def on_status(stage: str):
                if _cancelled():
                    raise RuntimeError("CANCELLED_BY_USER")
                if stage == "workflow_partial":
                    jobs[job_id]["use_partial_flow"] = True
                    return
                if stage == "workflow_full":
                    jobs[job_id]["use_partial_flow"] = False
                    if jobs[job_id].get("stage") in ("queued", "downloading"):
                        jobs[job_id]["stage_detail"] = "Downloading source video..."
                    return
                jobs[job_id]["stage"] = stage
                jobs[job_id]["updated_at"] = time.time()
                jobs[job_id]["logs"].append(f"Stage: {stage}")
                if stage in ("downloading", "queued"):
                    _set_progress(20.0)
                    jobs[job_id]["step_progress"] = 0.0
                    jobs[job_id]["stage_detail"] = (
                        "Reading video metadata & heatmap..."
                        if jobs[job_id].get("use_partial_flow")
                        else "Downloading source video..."
                    )
                elif stage == "checking_transcript":
                    _set_progress(30.0)
                    jobs[job_id]["step_progress"] = 0.0
                    jobs[job_id]["download_speed"] = ""
                    jobs[job_id]["download_eta"] = ""
                    jobs[job_id]["stage_detail"] = "Checking YouTube captions..."
                elif stage == "transcript_found":
                    _set_progress(50.0)
                    jobs[job_id]["step_progress"] = 100.0
                    jobs[job_id]["transcript_source"] = "YouTube Captions"
                    jobs[job_id]["download_speed"] = ""
                    jobs[job_id]["download_eta"] = ""
                    jobs[job_id]["stage_detail"] = "YouTube captions extracted"
                elif stage == "transcribing_groq":
                    _set_progress(40.0)
                    jobs[job_id]["step_progress"] = 0.0
                    jobs[job_id]["transcript_source"] = transcribe_provider_label()
                    jobs[job_id]["download_speed"] = ""
                    jobs[job_id]["download_eta"] = ""
                    jobs[job_id]["stage_detail"] = f"Transcribing audio with {transcribe_provider_label()}..."
                elif stage == "transcribing_gemini":
                    _set_progress(40.0)
                    jobs[job_id]["step_progress"] = 0.0
                    jobs[job_id]["transcript_source"] = "Gemini AI"
                    jobs[job_id]["download_speed"] = ""
                    jobs[job_id]["download_eta"] = ""
                    jobs[job_id]["stage_detail"] = "Transcribing audio with Gemini AI..."
                elif stage == "transcribing_elevenlabs":
                    _set_progress(40.0)
                    jobs[job_id]["step_progress"] = 0.0
                    jobs[job_id]["transcript_source"] = "ElevenLabs Scribe"
                    jobs[job_id]["download_speed"] = ""
                    jobs[job_id]["download_eta"] = ""
                    jobs[job_id]["stage_detail"] = "Transcribing audio with ElevenLabs Scribe..."
                elif stage == "transcribing_local":
                    _set_progress(40.0)
                    jobs[job_id]["step_progress"] = 0.0
                    jobs[job_id]["transcript_source"] = "Local Whisper"
                    jobs[job_id]["download_speed"] = ""
                    jobs[job_id]["download_eta"] = ""
                    jobs[job_id]["stage_detail"] = "Transcribing audio with local Faster-Whisper..."
                elif stage == "extracting_audio":
                    _set_progress(35.0)
                    jobs[job_id]["step_progress"] = 0.0
                    jobs[job_id]["download_speed"] = ""
                    jobs[job_id]["download_eta"] = ""
                    jobs[job_id]["stage_detail"] = "Downloading audio for transcription..."
                elif stage == "preparing_audio":
                    _set_progress(38.0)
                    jobs[job_id]["step_progress"] = 0.0
                    jobs[job_id]["download_speed"] = ""
                    jobs[job_id]["download_eta"] = ""
                    jobs[job_id]["stage_detail"] = "Preparing audio track with FFmpeg..."
                elif stage == "downloading_audio_signals":
                    _set_progress(52.0)
                    jobs[job_id]["step_progress"] = 0.0
                    jobs[job_id]["download_speed"] = ""
                    jobs[job_id]["download_eta"] = ""
                    jobs[job_id]["stage_detail"] = "Downloading audio for energy analysis..."
                elif stage == "uploading":
                    _set_progress(39.0)
                    jobs[job_id]["step_progress"] = 0.0
                    jobs[job_id]["download_speed"] = ""
                    jobs[job_id]["download_eta"] = ""
                    jobs[job_id]["stage_detail"] = "Uploading audio for transcription..."
                elif stage == "transcribing":
                    _set_progress(40.0)
                    jobs[job_id]["step_progress"] = 0.0
                    jobs[job_id]["download_speed"] = ""
                    jobs[job_id]["download_eta"] = ""
                    jobs[job_id]["stage_detail"] = "Transcribing audio..."
                elif stage == "reading_stream_signals":
                    _set_progress(65.0)
                    jobs[job_id]["download_speed"] = ""
                    jobs[job_id]["download_eta"] = ""
                    jobs[job_id]["stage_detail"] = "Reading the chat replay and donation alerts..."
                elif stage in ("ranking_highlights", "detecting_highlights"):
                    _set_progress(65.0)
                    jobs[job_id]["step_progress"] = 0.0
                    jobs[job_id]["download_speed"] = ""
                    jobs[job_id]["download_eta"] = ""
                    if jobs[job_id].get("analysis_mode") == "local":
                        jobs[job_id]["stage_detail"] = "Scoring heatmap, reactions, and hooks locally..."
                    else:
                        jobs[job_id]["stage_detail"] = "Analyzing viral hooks, emotion, and payoff..."
                elif stage == "fetching_sections":
                    jobs[job_id]["use_partial_flow"] = True
                    _set_progress(66.0)
                    jobs[job_id]["step_progress"] = 0.0
                    jobs[job_id]["download_speed"] = ""
                    jobs[job_id]["download_eta"] = ""
                    jobs[job_id]["stage_detail"] = "Preparing clip section downloads..."
                elif stage.startswith("fetching_sections_"):
                    jobs[job_id]["use_partial_flow"] = True
                    parts = stage.split("_")
                    if len(parts) >= 4 and parts[2].isdigit() and parts[3].isdigit():
                        done_s = int(parts[2])
                        tot_s = int(parts[3])
                        pct = 66.0 + (done_s / max(tot_s, 1)) * 6.0
                        _set_progress(round(pct, 1))
                        jobs[job_id]["step_progress"] = round((done_s / max(tot_s, 1)) * 100.0, 1)
                        active_s = min(done_s + 1, max(tot_s, 1))
                        jobs[job_id]["stage_detail"] = (
                            f"Downloaded {done_s}/{tot_s} clip sections"
                            if done_s >= tot_s and tot_s > 0
                            else f"Downloading section {active_s}/{tot_s} ({done_s}/{tot_s} ready)..."
                        )
                    jobs[job_id]["stage"] = "fetching_sections"
                    jobs[job_id]["download_speed"] = ""
                    jobs[job_id]["download_eta"] = ""
                elif stage.startswith("rendering_"):
                    parts = stage.split("_")
                    if len(parts) >= 3 and parts[1].isdigit() and parts[2].isdigit():
                        done_c = int(parts[1])
                        tot_c = int(parts[2])
                        pct = 72.0 + (done_c / max(tot_c, 1)) * 23.0
                        _set_progress(round(pct, 1))
                        jobs[job_id]["step_progress"] = round((done_c / max(tot_c, 1)) * 100.0, 1)
                        jobs[job_id]["stage_detail"] = (
                            f"Rendered {done_c}/{tot_c} clips"
                            if done_c >= tot_c and tot_c > 0
                            else f"Rendered {done_c}/{tot_c} clips (rendering next...)"
                        )
                    jobs[job_id]["stage"] = "rendering"
                    jobs[job_id]["download_speed"] = ""
                    jobs[job_id]["download_eta"] = ""
                elif stage in ("clipping", "rendering"):
                    _set_progress(72.0)
                    jobs[job_id]["step_progress"] = 0.0
                    jobs[job_id]["download_speed"] = ""
                    jobs[job_id]["download_eta"] = ""
                    ratio_label = req.aspect_ratio or "9:16"
                    jobs[job_id]["stage_detail"] = (
                        f"Rendering 16:9 clips (0/{req.num_clips} done)..."
                        if ratio_label in ("16:9", "original")
                        else f"Rendering {ratio_label} clips (0/{req.num_clips} done)..."
                    )
                elif stage == "saving":
                    _set_progress(96.0)
                    jobs[job_id]["step_progress"] = 100.0
                    jobs[job_id]["stage_detail"] = "Saving to Workspace..."
                elif stage == "done":
                    _set_progress(100.0)
                    jobs[job_id]["step_progress"] = 100.0
                    jobs[job_id]["stage_detail"] = "Complete"

            result = generate_shorts(
                youtube_url=local_video_path or url,
                num_clips=req.num_clips,
                aspect_ratio=req.aspect_ratio,
                download_format=req.quality,
                language=None,
                clip_language=req.clip_language or clip_language(),
                use_face_detect=req.use_face_detect,
                on_status=on_status,
                out_dir=job_output_dir,
                progress_hook=progress_hook,
                cancel_event=cancel_event,
                fast_mode=req.fast_mode,
                zero_api=True if (req.zero_api or llm_provider() == "local") else None,
                focus_prompt=req.focus_prompt,
                compile_mode=req.compile_mode,
                hook_5s=False,
                framing_mode=req.framing_mode,
                burn_captions=req.burn_captions,
                clip_duration_mode=req.clip_duration_mode,
                min_clip_sec=req.min_clip_sec,
                max_clip_sec=req.max_clip_sec,
            )

            if jobs.get(job_id, {}).get("cancelled"):
                return

            shorts_list = result.get("shorts", [])
            result_scoring_mode = result.get("scoring_mode") if isinstance(result, dict) else None
            cleaned_shorts = []
            for s in shorts_list:
                clip_path = s.get("clip_url")
                if clip_path and os.path.exists(clip_path):
                    filename = os.path.basename(clip_path)
                    web_url = f"/output/{job_id}/{filename}"
                    is_zero_api_clip = (
                        s.get("clip_mode") == "zero_api"
                        or (result_scoring_mode == "local" and s.get("score") is None)
                    )
                    if is_zero_api_clip:
                        clip_title = ""
                        clip_caption = ""
                        clip_score = None
                    else:
                        clip_title = s.get("title") or "Highlight"
                        clip_score = s.get("score", 0)
                        clip_caption = clean_caption(str(s.get("caption") or clip_title))
                    rec = {
                        "type": "video",
                        "title": clip_title,
                        "start_time": s.get("start_time"),
                        "end_time": s.get("end_time"),
                        "score": clip_score,
                        "caption": clip_caption,
                        "url": web_url,
                        "filename": filename,
                        "download_url": f"/api/download-file/{job_id}/{filename}",
                    }
                    if is_zero_api_clip:
                        rec["clip_mode"] = "zero_api"
                        rec["signal_tags"] = list(s.get("signal_tags") or [])
                    cleaned_shorts.append(rec)

            jobs[job_id]["results"] = cleaned_shorts
            jobs[job_id]["scoring_mode"] = result_scoring_mode
            if isinstance(result, dict):
                if result.get("requested_clips") is not None:
                    jobs[job_id]["requested_clips"] = result.get("requested_clips")
                if result.get("generated_clips") is not None:
                    jobs[job_id]["generated_clips"] = result.get("generated_clips")
                if result.get("token_usage"):
                    jobs[job_id]["token_usage"] = result.get("token_usage")
                count_note = str(result.get("clip_count_note") or "").strip()
                if count_note:
                    jobs[job_id]["warning"] = count_note
                    jobs[job_id]["logs"].append(count_note)
            jobs[job_id]["stage"] = "saving"
            jobs[job_id]["progress"] = 96.0
            jobs[job_id]["step_progress"] = 100.0
            jobs[job_id]["stage_detail"] = "Saving to Workspace..."
            jobs[job_id]["updated_at"] = time.time()

            # Register AI clips to Media Vault as Project & individual files
            try:
                source_title = "AI Shorts"
                if isinstance(result, dict) and result.get("title"):
                    source_title = result["title"]
                elif shorts_list and shorts_list[0].get("title"):
                    source_title = shorts_list[0]["title"]

                files_for_proj = []
                for s in shorts_list:
                    clip_path = s.get("clip_url")
                    if clip_path and os.path.exists(clip_path):
                        is_zero_api_clip = (
                            s.get("clip_mode") == "zero_api"
                            or (result_scoring_mode == "local" and s.get("score") is None)
                        )
                        if is_zero_api_clip:
                            item_title = ""
                            item_caption = ""
                            item_score = None
                        else:
                            item_title = s.get("title") or "Highlight"
                            item_score = s.get("score", 0)
                            item_caption = clean_caption(str(s.get("caption") or item_title))
                        proj_item = {
                            "file_path": clip_path,
                            "title": item_title,
                            "type": "video",
                            "score": item_score,
                            "caption": item_caption,
                            "start_time": s.get("start_time"),
                            "end_time": s.get("end_time"),
                            "aspect_ratio": req.aspect_ratio,
                            "burned_captions": bool(req.burn_captions),
                            "hook_5s": bool(s.get("hook_5s")),
                            "cue_spans": s.get("cue_spans"),
                        }
                        if is_zero_api_clip:
                            proj_item["clip_mode"] = "zero_api"
                            proj_item["signal_tags"] = list(s.get("signal_tags") or [])
                        files_for_proj.append(proj_item)

                saved_proj = _save_project_to_vault(
                    workspace_name=ws_name,
                    action=action,
                    platform=platform if platform != "unknown" else "youtube",
                    source_title=source_title,
                    files_to_save=files_for_proj,
                    source_url=None if local_video_path else url,
                    channel=result.get("channel") if isinstance(result, dict) else None,
                    transcribe_provider=result.get("transcribe_provider") if isinstance(result, dict) else None,
                    aspect_ratio=req.aspect_ratio,
                    transcript=result.get("transcript") if isinstance(result, dict) else None,
                    scoring_mode=result.get("scoring_mode") if isinstance(result, dict) else None,
                    download_mode=result.get("download_mode") if isinstance(result, dict) else None,
                    framing_mode=req.framing_mode,
                    hook_5s=False,
                    burn_captions=bool(req.burn_captions),
                )
                if saved_proj:
                    jobs[job_id]["project_id"] = saved_proj.get("project_id")
                    jobs[job_id]["workspace_name"] = saved_proj.get("workspace_name")
                    if _repoint_results_to_vault(job_id, saved_proj):
                        vault_saved = True
                jobs[job_id]["logs"].append(f"Saved to Workspace ({ws_name}).")
            except Exception as v_err:
                print(f"[Vault AI Clips Error] {v_err}", flush=True)
                jobs[job_id]["logs"].append(f"Workspace warning: {v_err}")

            if not _cancelled():
                jobs[job_id]["status"] = "completed"
                jobs[job_id]["stage"] = "done"
                jobs[job_id]["progress"] = 100.0

        elif action in ("type_yt_video", "type_yt_short", "type_kick_video"):
            if jobs.get(job_id, {}).get("cancelled"):
                return
            if local_video_path:
                jobs[job_id]["stage"] = "saving"
                jobs[job_id]["progress"] = 50.0
                jobs[job_id]["logs"].append("Preparing uploaded video...")
                file_path = os.path.join(job_output_dir, os.path.basename(local_video_path))
                shutil.copy2(local_video_path, file_path)
            else:
                jobs[job_id]["stage"] = "downloading"
                jobs[job_id]["logs"].append(
                    f"Downloading {'Kick' if platform == 'kick' else 'YouTube'} video ({req.quality}p)..."
                )

                file_path = download_youtube_video(
                    url,
                    job_output_dir,
                    req.quality,
                    progress_hook=progress_hook,
                )
            if jobs.get(job_id, {}).get("cancelled"):
                return

            actual_reencode, _, _ = _evaluate_video_reencode(
                file_path,
                ratio=req.aspect_ratio,
            )
            if actual_reencode:
                jobs[job_id]["stage"] = "rendering"
                jobs[job_id]["stage_detail"] = f"Converting to {req.aspect_ratio} aspect ratio"
                jobs[job_id]["progress"] = 70.0
                jobs[job_id]["download_speed"] = ""
                jobs[job_id]["download_eta"] = ""
                jobs[job_id]["logs"].append(f"Converting video to {req.aspect_ratio} aspect ratio...")
                try:
                    file_path = format_video_target(
                        file_path,
                        ratio=req.aspect_ratio,
                        cancel_event=cancel_event,
                    )
                except Exception as fmt_err:
                    print(f"[Format Video Error] {fmt_err}", flush=True)
                    jobs[job_id]["logs"].append(f"Format conversion warning: {fmt_err}")

            filename = os.path.basename(file_path)

            jobs[job_id]["results"] = [{
                "type": "video",
                "title": filename,
                "url": f"/output/{job_id}/{filename}",
                "filename": filename,
                "download_url": f"/api/download-file/{job_id}/{filename}",
            }]

            jobs[job_id]["stage"] = "saving"
            jobs[job_id]["progress"] = 95.0

            # Register to Media Vault
            try:
                saved_proj = _save_project_to_vault(
                    workspace_name=ws_name,
                    action=action,
                    platform="local" if local_video_path else ("kick" if platform == "kick" else "youtube"),
                    source_title=filename,
                    source_url=None if local_video_path else url,
                    files_to_save=[{
                        "file_path": file_path,
                        "title": filename,
                        "type": "video",
                        "quality": req.quality,
                        # Persisted so the workspace can label each file with the ratio
                        # it was rendered at without guessing from the pixels.
                        "aspect_ratio": req.aspect_ratio,
                    }],
                )
                if saved_proj:
                    jobs[job_id]["project_id"] = saved_proj.get("project_id")
                    jobs[job_id]["workspace_name"] = saved_proj.get("workspace_name")
                    if _repoint_results_to_vault(job_id, saved_proj):
                        vault_saved = True
                jobs[job_id]["logs"].append(f"Saved to Workspace ({ws_name}).")
            except Exception as v_err:
                print(f"[Vault Error] {v_err}", flush=True)
                jobs[job_id]["logs"].append(f"Workspace warning: {v_err}")

            if not _cancelled():
                jobs[job_id]["status"] = "completed"
                jobs[job_id]["stage"] = "done"
                jobs[job_id]["progress"] = 100.0

        elif action in ("type_ig_reels", "ig_reels"):
            if jobs.get(job_id, {}).get("cancelled"):
                return
            jobs[job_id]["stage"] = "downloading"
            jobs[job_id]["logs"].append("Downloading Instagram Reel (full quality)...")

            file_path = download_instagram_reels(url, job_output_dir, progress_hook=progress_hook)
            if jobs.get(job_id, {}).get("cancelled"):
                return
            filename = os.path.basename(file_path)

            jobs[job_id]["results"] = [{
                "type": "video",
                "title": filename,
                "url": f"/output/{job_id}/{filename}",
                "filename": filename,
                "download_url": f"/api/download-file/{job_id}/{filename}",
            }]

            jobs[job_id]["stage"] = "saving"
            jobs[job_id]["progress"] = 95.0

            # Register to Media Vault
            try:
                saved_proj = _save_project_to_vault(
                    workspace_name=ws_name,
                    action=action,
                    platform="instagram",
                    source_title=filename,
                    source_url=url,
                    files_to_save=[{"file_path": file_path, "title": filename, "type": "video"}],
                )
                if saved_proj:
                    jobs[job_id]["project_id"] = saved_proj.get("project_id")
                    jobs[job_id]["workspace_name"] = saved_proj.get("workspace_name")
                    if _repoint_results_to_vault(job_id, saved_proj):
                        vault_saved = True
                jobs[job_id]["logs"].append(f"Saved to Workspace ({ws_name}).")
            except Exception as v_err:
                print(f"[Vault Error] {v_err}", flush=True)
                jobs[job_id]["logs"].append(f"Workspace warning: {v_err}")

            if not _cancelled():
                jobs[job_id]["status"] = "completed"
                jobs[job_id]["stage"] = "done"
                jobs[job_id]["progress"] = 100.0

        elif action in ("type_tt_video", "tt_video"):
            if jobs.get(job_id, {}).get("cancelled"):
                return
            jobs[job_id]["stage"] = "downloading"
            jobs[job_id]["logs"].append("Downloading TikTok video (no watermark)...")

            file_path = download_tiktok_video(url, job_output_dir, progress_hook=progress_hook)
            if jobs.get(job_id, {}).get("cancelled"):
                return
            filename = os.path.basename(file_path)

            jobs[job_id]["results"] = [{
                "type": "video",
                "title": filename,
                "url": f"/output/{job_id}/{filename}",
                "filename": filename,
                "download_url": f"/api/download-file/{job_id}/{filename}",
            }]

            jobs[job_id]["stage"] = "saving"
            jobs[job_id]["progress"] = 95.0

            # Register to Media Vault
            try:
                saved_proj = _save_project_to_vault(
                    workspace_name=ws_name,
                    action=action,
                    platform="tiktok",
                    source_title=filename,
                    source_url=url,
                    files_to_save=[{"file_path": file_path, "title": filename, "type": "video"}],
                )
                if saved_proj:
                    jobs[job_id]["project_id"] = saved_proj.get("project_id")
                    jobs[job_id]["workspace_name"] = saved_proj.get("workspace_name")
                    if _repoint_results_to_vault(job_id, saved_proj):
                        vault_saved = True
                jobs[job_id]["logs"].append(f"Saved to Workspace ({ws_name}).")
            except Exception as v_err:
                print(f"[Vault Error] {v_err}", flush=True)
                jobs[job_id]["logs"].append(f"Workspace warning: {v_err}")

            if not _cancelled():
                jobs[job_id]["status"] = "completed"
                jobs[job_id]["stage"] = "done"
                jobs[job_id]["progress"] = 100.0

        elif action in ("type_yt_mp3", "type_ig_mp3", "type_tt_mp3", "type_kick_mp3", "mp3"):
            if jobs.get(job_id, {}).get("cancelled"):
                return
            jobs[job_id]["stage"] = "downloading"
            jobs[job_id]["logs"].append("Extracting 320 kbps MP3 audio...")

            def mp3_postprocessor_hook(d: dict):
                if jobs.get(job_id, {}).get("cancelled"):
                    raise RuntimeError("CANCELLED_BY_USER")
                if d.get("status") == "started" and d.get("postprocessor") == "ExtractAudio":
                    jobs[job_id]["stage"] = "saving"
                    jobs[job_id]["progress"] = 90.0
                    jobs[job_id]["download_speed"] = ""
                    jobs[job_id]["download_eta"] = ""
                    jobs[job_id]["stage_detail"] = "Converting to 320 kbps MP3..."

            mp3_meta: Dict[str, Any] = {}
            file_path = download_mp3(
                url,
                job_output_dir,
                progress_hook=progress_hook,
                postprocessor_hook=mp3_postprocessor_hook,
                meta_out=mp3_meta,
            )
            if jobs.get(job_id, {}).get("cancelled"):
                return
            filename = os.path.basename(file_path)
            cover_path = mp3_meta.get("thumbnail_path") or ""
            cover_url = (
                f"/output/{job_id}/{os.path.basename(cover_path)}"
                if cover_path and os.path.isfile(cover_path)
                else (mp3_meta.get("thumbnail_url") or "")
            )

            jobs[job_id]["results"] = [{
                "type": "audio",
                "title": filename,
                "url": f"/output/{job_id}/{filename}",
                "filename": filename,
                "download_url": f"/api/download-file/{job_id}/{filename}",
                "thumbnail": cover_url,
            }]

            jobs[job_id]["stage"] = "saving"
            jobs[job_id]["progress"] = 95.0
            jobs[job_id]["stage_detail"] = "Saving to Workspace..."

            # Register to Media Vault
            try:
                saved_proj = _save_project_to_vault(
                    workspace_name=ws_name,
                    action=action,
                    platform=platform if platform != "unknown" else "youtube",
                    source_title=filename,
                    source_url=url,
                    files_to_save=[{
                        "file_path": file_path,
                        "title": filename,
                        "type": "audio",
                        "thumbnail_path": cover_path,
                        "thumbnail": cover_url,
                    }],
                )
                if saved_proj:
                    jobs[job_id]["project_id"] = saved_proj.get("project_id")
                    jobs[job_id]["workspace_name"] = saved_proj.get("workspace_name")
                    if _repoint_results_to_vault(job_id, saved_proj):
                        vault_saved = True
                jobs[job_id]["logs"].append(f"Saved to Workspace ({ws_name}).")
            except Exception as v_err:
                print(f"[Vault Error] {v_err}", flush=True)
                jobs[job_id]["logs"].append(f"Workspace warning: {v_err}")

            if not _cancelled():
                jobs[job_id]["status"] = "completed"
                jobs[job_id]["stage"] = "done"
                jobs[job_id]["progress"] = 100.0

        elif action in ("type_yt_clip", "manual_clip"):
            if jobs.get(job_id, {}).get("cancelled"):
                return

            # Prepare segments
            raw_segments = req.segments or []
            if not raw_segments:
                raw_segments = [{"start_time": req.start_time, "end_time": req.end_time}]

            valid_segments = []
            for s in raw_segments:
                s_start = (s.get("start_time") or "00:00").strip()
                s_end = (s.get("end_time") or "00:30").strip()
                st_s = parse_timestamp(s_start)
                et_s = parse_timestamp(s_end)
                if et_s <= st_s:
                    et_s = st_s + 30.0
                    if et_s >= 3600:
                        s_end = f"{int(et_s // 3600):02d}:{int((et_s % 3600) // 60):02d}:{int(et_s % 60):02d}"
                    else:
                        s_end = f"{int(et_s // 60):02d}:{int(et_s % 60):02d}" 
                valid_segments.append({
                    "start_time": s_start,
                    "end_time": s_end,
                    "start_s": st_s,
                    "end_s": et_s,
                })

            if local_video_path:
                full_path = local_video_path
                title = os.path.splitext(os.path.basename(local_video_path))[0] or "video"
                channel = ""
            else:
                jobs[job_id]["stage"] = "downloading"
                jobs[job_id]["logs"].append("Downloading source video...")

                base_opts = {
                    "format": (
                        "bestvideo[height<=1080]+bestaudio[format_note*=original]/"
                        "bestvideo[height<=1080]+bestaudio/best"
                    ),
                    "format_sort": CLIPPER_FORMAT_SORT,
                    "outtmpl": os.path.join(job_output_dir, "full.%(ext)s"),
                    "merge_output_format": "mp4",
                    "noplaylist": True,
                    "match_filter": reject_active_livestream_filter,
                }
                if progress_hook:
                    base_opts["progress_hooks"] = [progress_hook]
                opts = get_ytdl_base_opts(base_opts)

                def _run_trim_dl(cur_opts):
                    with create_youtube_dl(cur_opts) as ydl:
                        return ydl.extract_info(url, download=True)

                info = run_ydl_with_cookie_fallback(opts, _run_trim_dl)
                title = info.get("title", "video")
                channel = info.get("uploader") or info.get("channel") or ""

                full_path = None
                for ext in ["mp4", "mkv", "webm"]:
                    cand = os.path.join(job_output_dir, f"full.{ext}")
                    if os.path.exists(cand):
                        full_path = cand
                        break
                if not full_path:
                    raise RuntimeError("Downloaded file was not found")

            if jobs.get(job_id, {}).get("cancelled"):
                return

            jobs[job_id]["stage"] = "clipping"
            jobs[job_id]["progress"] = 70.0
            jobs[job_id]["download_speed"] = ""
            jobs[job_id]["download_eta"] = ""

            clean = sanitize_title(title)
            is_multi = len(valid_segments) > 1
            results = []
            files_to_save = []

            for idx, seg in enumerate(valid_segments):
                if jobs.get(job_id, {}).get("cancelled"):
                    return
                st_str = seg["start_time"]
                et_str = seg["end_time"]
                suffix = f"_clip_{idx+1}" if is_multi else "_clip"
                out_filename = f"{clean}{suffix}.mp4"
                out_clip_path = os.path.join(job_output_dir, out_filename)

                jobs[job_id]["logs"].append(f"Trimming segment #{idx+1} ({st_str} - {et_str})...")
                extract_clip_segment(
                    full_path,
                    out_clip_path,
                    seg["start_s"],
                    seg["end_s"],
                    ratio=req.aspect_ratio,
                    cancel_event=cancel_event,
                )

                clip_title = f"Clip #{idx+1} ({st_str} - {et_str})" if is_multi else f"Clip ({st_str} - {et_str})"
                results.append({
                    "type": "video",
                    "title": clip_title,
                    "url": f"/output/{job_id}/{out_filename}",
                    "filename": out_filename,
                    "download_url": f"/api/download-file/{job_id}/{out_filename}",
                    "start_time": st_str,
                    "end_time": et_str,
                    "aspect_ratio": req.aspect_ratio,
                })
                files_to_save.append({
                    "file_path": out_clip_path,
                    "title": clip_title,
                    "type": "video",
                    "start_time": st_str,
                    "end_time": et_str,
                    "aspect_ratio": req.aspect_ratio,
                })

            jobs[job_id]["results"] = results
            jobs[job_id]["stage"] = "saving"
            jobs[job_id]["progress"] = 95.0

            # Register to Media Vault. Both single and multi trims become a workspace,
            # otherwise "Open Workspace" had no project to open for a one-segment trim.
            try:
                saved_proj = _save_project_to_vault(
                    workspace_name=ws_name,
                    action=action,
                    platform="youtube",
                    source_title=title,
                    source_url=url,
                    channel=channel,
                    aspect_ratio=req.aspect_ratio,
                    files_to_save=files_to_save,
                )
                if saved_proj:
                    jobs[job_id]["project_id"] = saved_proj.get("project_id")
                    jobs[job_id]["workspace_name"] = saved_proj.get("workspace_name")
                    if _repoint_results_to_vault(job_id, saved_proj):
                        vault_saved = True
                jobs[job_id]["logs"].append(
                    f"Saved to Trim Workspace: {ws_name} ({len(files_to_save)} clip(s))."
                )
            except Exception as v_err:
                print(f"[Vault Trimmer Error] {v_err}", flush=True)
                jobs[job_id]["logs"].append(f"Workspace warning: {v_err}")

            if not _cancelled():
                jobs[job_id]["status"] = "completed"
                jobs[job_id]["stage"] = "done"
                jobs[job_id]["progress"] = 100.0

        else:
            raise ValueError(f"Unknown action: {action}")

    except Exception as e:
        if str(e) == "CANCELLED_BY_USER" or _cancelled():
            if job_id in jobs:
                jobs[job_id]["status"] = "cancelled"
                jobs[job_id]["stage"] = "cancelled"
                jobs[job_id]["logs"].append("Job cancelled by user.")
            return
        import traceback
        traceback.print_exc()
        if job_id in jobs:
            message = friendly_error_message(e)
            jobs[job_id]["status"] = "failed"
            jobs[job_id]["error"] = message
            jobs[job_id]["error_detail"] = str(e)
            jobs[job_id]["logs"].append(f"Error: {message}")
    finally:
        # The worker owns cleanup: deleting the folder from the cancel endpoint
        # pulled the rug out from under yt-dlp/ffmpeg still writing into it.
        job_finished.add(job_id)
        final_status = (jobs.get(job_id) or {}).get("status")
        if _cancelled() or final_status == "failed" or vault_saved:
            _cleanup_job_output(job_id)
        else:
            try:
                _save_job(job_id)
            except OSError as e:
                logger.warning(f"Could not save job {job_id}: {e}")
        try:
            prune_video_cache()
        except Exception:
            pass


def _missing_ai_clip_api_keys() -> Optional[str]:
    """Return a clear message if required AI Short Clips API keys are missing before starting download."""
    if free_fast_mode():
        return None
    missing: List[str] = []
    active_llm = llm_provider()
    if active_llm == "local":
        return None
    if active_llm == "gemini":
        if not os.getenv("GEMINI_API_KEY", "").strip():
            missing.append("Gemini")
    elif active_llm == "openai":
        if not os.getenv("OPENAI_API_KEY", "").strip():
            missing.append("OpenAI")
    elif active_llm == "antigravity":
        from .clipper.antigravity_acp import is_available
        if not is_available():
            missing.append("Antigravity CLI")

    active_transcribe = transcribe_provider()
    if active_transcribe in ("auto", "youtube", "whisper"):
        pass
    elif active_transcribe == "groq":
        if not os.getenv("GROQ_API_KEY", "").strip() and "Groq" not in missing:
            missing.append("Groq")
    elif active_transcribe == "gemini":
        if not os.getenv("GEMINI_API_KEY", "").strip() and "Gemini" not in missing:
            missing.append("Gemini")
    elif active_transcribe == "elevenlabs":
        if not os.getenv("ELEVENLABS_API_KEY", "").strip():
            missing.append("ElevenLabs")

    if not missing:
        return None
    if len(missing) == 1:
        only = missing[0]
        if only in ("Groq", "ElevenLabs"):
            return f"{only} API key is required for audio transcription in AI Short Clips."
        return f"{only} API key is required for AI Short Clips."
    joined = " and ".join(missing)
    return f"{joined} API keys are required for AI Short Clips."


@app.post("/api/upload-video")
async def api_upload_video(
    request: Request,
    filename: str = Query("video.mp4"),
):
    display_name = os.path.basename(filename or "video.mp4").strip() or "video.mp4"
    ext = os.path.splitext(display_name)[1].lower()
    if ext not in ALLOWED_LOCAL_VIDEO_EXTS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported video format ({ext or 'unknown'}). Allowed: MP4, MOV, MKV, WebM.",
        )

    safe_stem = sanitize_title(os.path.splitext(display_name)[0] or "video")
    safe_name = f"{safe_stem}{ext}"
    upload_id = uuid.uuid4().hex[:12]
    upload_dir = os.path.join(_uploads_root(), upload_id)
    os.makedirs(upload_dir, exist_ok=True)
    target_path = os.path.join(upload_dir, safe_name)

    total_bytes = 0
    try:
        with open(target_path, "wb") as out_f:
            async for chunk in request.stream():
                if not chunk:
                    continue
                total_bytes += len(chunk)
                if total_bytes > MAX_LOCAL_VIDEO_BYTES:
                    raise HTTPException(status_code=413, detail="Video file exceeds 2 GB upload limit.")
                out_f.write(chunk)
        if total_bytes <= 0:
            raise HTTPException(status_code=400, detail="Uploaded video file is empty.")
        meta = await asyncio.to_thread(_probe_local_video_meta, target_path)
        return {
            "upload_id": upload_id,
            "filename": safe_name,
            "size_bytes": total_bytes,
            "duration": meta["duration"],
            "width": meta["width"],
            "height": meta["height"],
        }
    except HTTPException:
        shutil.rmtree(upload_dir, ignore_errors=True)
        raise
    except ValueError as err:
        shutil.rmtree(upload_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail=str(err))
    except Exception as err:
        shutil.rmtree(upload_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=f"Failed to process uploaded video: {err}")


@app.post("/api/process")
async def api_process(req: ProcessRequest, background_tasks: BackgroundTasks):
    local_video_path: Optional[str] = None
    if req.local_video_id:
        if req.action not in _LOCAL_VIDEO_ACTIONS:
            raise HTTPException(
                status_code=400,
                detail="Uploaded video files support AI Short Clips, Full Video Studio, and Video Trimmer only.",
            )
        try:
            local_video_path = _safe_local_upload_path(req.local_video_id)
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err))
    else:
        problem = external_url_problem(req.url)
        if problem:
            raise HTTPException(status_code=400, detail=problem)
        req = _enforce_youtube_short_policy(req)
        _enforce_ai_clip_platform_policy(req)
    if req.action in ("type_yt_ai_clip", "ai_clip") and free_fast_mode():
        req = req.model_copy(update={"zero_api": True, "fast_mode": True})
    if req.action in ("type_yt_ai_clip", "ai_clip") and local_video_path and transcribe_provider() == "youtube":
        raise HTTPException(
            status_code=400,
            detail="Uploaded local videos have no YouTube captions. Switch Transcription provider in Settings to Auto, Local Whisper, or a cloud speech-to-text provider.",
        )
    if req.action in ("type_yt_ai_clip", "ai_clip") and not req.zero_api:
        missing_key_msg = _missing_ai_clip_api_keys()
        if missing_key_msg:
            raise HTTPException(
                status_code=400,
                detail=missing_key_msg,
                headers={"X-Luna-Error-Code": "MISSING_API_KEYS"},
            )

    # Strict pre-generation check: custom clip counts > 10 (11-15) require a video strictly longer than 30 minutes
    if req.action in ("type_yt_ai_clip", "ai_clip") and req.num_clips > 10:
        from .clipper.downloader import (
            _extract_youtube_video_id,
            _load_download_info_sidecar,
            probe_youtube_metadata,
            shared_video_cache_dir,
        )
        from .clipper.pipeline import _probe_local_media_duration, validate_clip_count_for_duration

        pre_dur: Optional[float] = None
        if local_video_path:
            pre_dur = await asyncio.to_thread(_probe_local_media_duration, local_video_path)
        else:
            vid = _extract_youtube_video_id(req.url)
            if vid:
                cached_meta = _load_download_info_sidecar([shared_video_cache_dir()], vid)
                if cached_meta and float(cached_meta.get("duration") or 0.0) > 0.0:
                    pre_dur = float(cached_meta["duration"])
            if pre_dur is None:
                try:
                    probed = await asyncio.to_thread(probe_youtube_metadata, req.url)
                    if probed and float(probed.get("duration") or 0.0) > 0.0:
                        pre_dur = float(probed["duration"])
                except Exception as probe_err:
                    print(f"[api/process] custom clip duration pre-check fallback to worker ({probe_err})", flush=True)
        try:
            validate_clip_count_for_duration(req.num_clips, pre_dur)
        except ValueError as dur_err:
            raise HTTPException(
                status_code=400,
                detail=str(dur_err),
                headers={"X-Luna-Error-Code": "DURATION_TOO_SHORT_FOR_CUSTOM_CLIPS"},
            )

    # Validate trim input before accepting the job: a bad timestamp used to become
    # a clip rendered at the wrong offset instead of a 400.
    if req.action in ("type_yt_clip", "manual_clip"):
        segments = req.segments or [{"start_time": req.start_time, "end_time": req.end_time}]
        for seg in segments:
            try:
                start_s = parse_timestamp(seg.get("start_time") or "00:00")
                end_s = parse_timestamp(seg.get("end_time") or "00:30")
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))
            if end_s <= start_s:
                raise HTTPException(status_code=400, detail="End time must be after start time")

    resolved_ws_name = req.workspace_name
    if not resolved_ws_name:
        if req.workspace_mode == "existing":
            raise HTTPException(status_code=400, detail="Select an existing workspace to continue.")
        resolved_ws_name = f"Workspace {get_next_workspace_index():02d}"
        req = req.model_copy(update={"workspace_name": resolved_ws_name})

    try:
        validate_workspace_assignment(
            action=req.action,
            workspace_name=resolved_ws_name,
            workspace_mode=req.workspace_mode,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    _prune_old_jobs(50)
    job_id = str(uuid.uuid4())[:8]
    effective_analysis_mode = "local" if (req.zero_api or llm_provider() == "local") else llm_provider()
    jobs[job_id] = {
        "id": job_id,
        "url": f"local://{os.path.basename(local_video_path)}" if local_video_path else req.url.strip(),
        "local_video_id": req.local_video_id,
        "action": req.action,
        "quality": req.quality,
        "workspace_name": req.workspace_name or "Workspace 01",
        "fast_mode": bool(req.fast_mode),
        "use_partial_flow": bool(req.fast_mode),
        "analysis_mode": effective_analysis_mode,
        "transcript_source": "",
        "status": "queued",
        "stage": "queued",
        "stage_detail": "",
        "progress": 0.0,
        "step_progress": 0.0,
        "updated_at": time.time(),
        "download_speed": "",
        "download_eta": "",
        "download_frags": "",
        "cancelled": False,
        "logs": ["Job added to queue..."],
        "results": [],
        "project_id": None,
        "error": None,
    }
    job_cancel_events[job_id] = threading.Event()
    job_finished.discard(job_id)
    job_requests[job_id] = req.model_dump()

    background_tasks.add_task(_worker_process, job_id, req)
    return {"job_id": job_id, "status": "queued"}


def _retryable(job_id: str) -> bool:
    job = jobs.get(job_id) or {}
    return job.get("status") == "failed" and job_id in job_finished and job_id in job_requests


@app.post("/api/retry/{job_id}")
async def api_retry(job_id: str, background_tasks: BackgroundTasks):
    """Run a failed job again in its own folder, so finished or partial downloads are reused."""
    with _JOBS_LOCK:
        if job_id not in jobs:
            raise HTTPException(status_code=404, detail="Job not found")
        if not _retryable(job_id):
            raise HTTPException(status_code=409, detail="Only a failed job can be retried")
        saved_req = dict(job_requests[job_id])
    try:
        req = ProcessRequest(**saved_req)
    except Exception:
        raise HTTPException(status_code=409, detail="This job's saved settings are no longer valid")
    problem = external_url_problem(req.url)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    req = _enforce_youtube_short_policy(req)
    _enforce_ai_clip_platform_policy(req)
    if req.action in ("type_yt_ai_clip", "ai_clip") and free_fast_mode():
        req = req.model_copy(update={"zero_api": True, "fast_mode": True})
    if req.action in ("type_yt_ai_clip", "ai_clip") and not req.zero_api:
        missing_key_msg = _missing_ai_clip_api_keys()
        if missing_key_msg:
            raise HTTPException(
                status_code=400,
                detail=missing_key_msg,
                headers={"X-Luna-Error-Code": "MISSING_API_KEYS"},
            )

    # Strict pre-generation check: custom clip counts > 10 (11-15) require a video strictly longer than 30 minutes
    if req.action in ("type_yt_ai_clip", "ai_clip") and req.num_clips > 10:
        from .clipper.downloader import (
            _extract_youtube_video_id,
            _load_download_info_sidecar,
            probe_youtube_metadata,
            shared_video_cache_dir,
        )
        from .clipper.pipeline import validate_clip_count_for_duration

        pre_dur: Optional[float] = None
        vid = _extract_youtube_video_id(req.url)
        if vid:
            cached_meta = _load_download_info_sidecar([shared_video_cache_dir()], vid)
            if cached_meta and float(cached_meta.get("duration") or 0.0) > 0.0:
                pre_dur = float(cached_meta["duration"])
        if pre_dur is None:
            try:
                probed = await asyncio.to_thread(probe_youtube_metadata, req.url)
                if probed and float(probed.get("duration") or 0.0) > 0.0:
                    pre_dur = float(probed["duration"])
            except Exception as probe_err:
                print(f"[api/process] custom clip duration pre-check fallback to worker ({probe_err})", flush=True)
        try:
            validate_clip_count_for_duration(req.num_clips, pre_dur)
        except ValueError as dur_err:
            raise HTTPException(
                status_code=400,
                detail=str(dur_err),
                headers={"X-Luna-Error-Code": "DURATION_TOO_SHORT_FOR_CUSTOM_CLIPS"},
            )

    with _JOBS_LOCK:
        if job_id not in jobs:
            raise HTTPException(status_code=404, detail="Job not found")
        if not _retryable(job_id):
            raise HTTPException(status_code=409, detail="Only a failed job can be retried")
        jobs[job_id].update(
            quality=req.quality,
            status="queued", stage="queued", stage_detail="", progress=0.0,
            step_progress=0.0, updated_at=time.time(),
            cancelled=False, results=[], error=None, error_detail=None,
        )
        jobs[job_id]["logs"].append("Retrying...")
        job_cancel_events[job_id] = threading.Event()
        job_finished.discard(job_id)
    background_tasks.add_task(_worker_process, job_id, req)
    return {"job_id": job_id, "status": "queued"}


@app.get("/api/status/{job_id}")
async def api_status(job_id: str):
    snapshot = await _snapshot_job(job_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Job not found")
    with _JOBS_LOCK:
        retryable = _retryable(job_id)
    idle_sec = round(max(0.0, time.time() - float(snapshot.get("updated_at") or time.time())), 1)
    return {**snapshot, "idle_sec": idle_sec, "retryable": retryable}


def _resolve_job_result_file(job_id: str, filename: str) -> Optional[str]:
    """Resolve a result file from output/<job_id>/ or its saved Media Vault copy."""
    try:
        out_path = _safe_output_file(job_id, filename)
        if os.path.isfile(out_path):
            return out_path
    except HTTPException:
        pass
    job = jobs.get(job_id) or {}
    vault_root = get_storage_root()
    for item in job.get("results") or []:
        if not isinstance(item, dict):
            continue
        if item.get("filename") != filename:
            continue
        vpath = item.get("vault_file_path")
        if vpath and os.path.isfile(vpath) and _path_is_inside(vpath, [vault_root]):
            return vpath
    return None


@app.get("/api/download-file/{job_id}/{filename}")
async def api_download_file(job_id: str, filename: str):
    file_path = _resolve_job_result_file(job_id, filename)
    if not file_path:
        # Validate path safety so bad inputs still raise 400 instead of 404
        _safe_output_file(job_id, filename)
        raise HTTPException(status_code=404, detail="File not found")

    # FileResponse already builds an RFC 5987 filename; the manual header we used to
    # add crashed with UnicodeEncodeError for any emoji/CJK title.
    return FileResponse(
        file_path,
        filename=filename,
        media_type="application/octet-stream",
    )


@app.get("/api/vault/download/{item_id}")
async def api_vault_download_file(item_id: str):
    vault_root = get_storage_root()
    target_path: Optional[str] = None
    target_name: Optional[str] = None

    # Fast O(1) lookup across recent in-memory job results first
    for job in list(jobs.values()):
        for item in job.get("results") or []:
            if isinstance(item, dict) and item.get("vault_item_id") == item_id:
                cand = item.get("vault_file_path")
                if cand and os.path.isfile(cand) and _path_is_inside(cand, [vault_root]):
                    target_path = cand
                    target_name = item.get("filename") or os.path.basename(cand)
                    break
        if target_path:
            break

    if not target_path:
        vault_items = await asyncio.to_thread(list_vault_items)
        for v_item in vault_items:
            if v_item.get("id") == item_id:
                cand = v_item.get("file_path")
                if cand and os.path.isfile(cand) and _path_is_inside(cand, [vault_root]):
                    target_path = cand
                    target_name = v_item.get("filename") or os.path.basename(cand)
                break

    if not target_path or not os.path.isfile(target_path):
        raise HTTPException(status_code=404, detail="Vault file not found")

    return FileResponse(
        target_path,
        filename=target_name or os.path.basename(target_path),
        media_type="application/octet-stream",
    )


def _remove_temp_file(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _unique_zip_arcname(filename: str, seen_names: set[str]) -> str:
    stem, ext = os.path.splitext(filename)
    candidate = filename
    counter = 2
    while candidate.lower() in seen_names:
        candidate = f"{stem}_{counter}{ext}"
        counter += 1
    seen_names.add(candidate.lower())
    return candidate


@app.get("/api/download-zip/{job_id}")
async def api_download_zip(job_id: str, background_tasks: BackgroundTasks):
    if job_id not in jobs or jobs[job_id].get("status") != "completed":
        raise HTTPException(status_code=400, detail="Job is not complete or was not found")

    _safe_output_job_dir(job_id)
    vault_root = get_storage_root()
    entries: List[Tuple[str, str]] = []
    seen_paths: set[str] = set()
    seen_arcnames: set[str] = set()

    for item in jobs[job_id].get("results") or []:
        if not isinstance(item, dict):
            continue
        fname = item.get("filename")
        if not isinstance(fname, str) or not fname.strip():
            continue
        vpath = item.get("vault_file_path")
        if isinstance(vpath, str) and vpath and os.path.isfile(vpath) and _path_is_inside(vpath, [vault_root]):
            file_full: Optional[str] = vpath
        else:
            file_full = _resolve_job_result_file(job_id, fname)
        if not file_full or not os.path.isfile(file_full):
            continue
        norm_path = os.path.normcase(os.path.abspath(file_full))
        if norm_path in seen_paths:
            continue
        base_name = os.path.basename(fname)
        if base_name in ("", ".", ".."):
            continue
        seen_paths.add(norm_path)
        entries.append((file_full, _unique_zip_arcname(base_name, seen_arcnames)))

    if not entries:
        raise HTTPException(status_code=404, detail="No downloadable files found for this job")

    zip_filename = f"media_{job_id}.zip"
    fd, zip_path = tempfile.mkstemp(prefix=f"luna_{job_id}_", suffix=".zip")
    try:
        os.close(fd)
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zipf:
            for file_full, arcname in entries:
                zipf.write(file_full, arcname=arcname)
    except BaseException:
        _remove_temp_file(zip_path)
        raise

    # Temporary file, removed after the response is sent instead of piling up in output/.
    background_tasks.add_task(_remove_temp_file, zip_path)
    return FileResponse(zip_path, filename=zip_filename, media_type="application/zip")


@app.post("/api/cancel/{job_id}")
async def api_cancel(job_id: str):
    with _JOBS_LOCK:
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found")

        if job.get("status") in ("completed", "failed", "cancelled"):
            # Cancelling a finished job used to delete its output folder, so every
            # download link for that job started returning 404.
            return {"status": job.get("status"), "job_id": job_id, "detail": "Job already finished"}

        event = job_cancel_events.setdefault(job_id, threading.Event())
        event.set()
        job["cancelled"] = True
        job["status"] = "cancelled"
        job["stage"] = "cancelled"
        job["logs"].append("Cancellation requested; stopping the worker...")

    # The worker owns the folder cleanup (it may still be writing while ffmpeg/yt-dlp
    # are alive; deleting underneath them produced WinError 32 and orphaned partials).
    return {"status": "cancelled", "job_id": job_id}


# Media vault routes
@app.get("/api/vault")
async def api_get_vault():
    # Full-tree walks are blocking; keep them off the event loop.
    items = await asyncio.to_thread(list_vault_items)
    stats = await asyncio.to_thread(get_storage_stats)
    return {"items": items, "stats": stats}


@app.get("/api/vault/projects")
async def api_get_vault_projects():
    projects = await asyncio.to_thread(list_vault_projects)
    stats = await asyncio.to_thread(get_storage_stats)
    next_index = await asyncio.to_thread(get_next_workspace_index)
    return {
        "projects": projects,
        "stats": stats,
        "next_workspace_index": next_index,
    }


@app.patch("/api/vault/project/{project_id}/rename")
async def api_rename_vault_project(project_id: str, req: RenameProjectRequest):
    if await asyncio.to_thread(workspace_name_taken, req.new_name, project_id):
        raise HTTPException(status_code=409, detail="Another workspace already uses that name")
    success = await asyncio.to_thread(rename_vault_project, project_id, req.new_name)
    if not success:
        raise HTTPException(status_code=404, detail="Project not found")
    return {"status": "renamed", "project_id": project_id, "new_name": req.new_name}


@app.patch("/api/vault/item/{item_id}/rename")
async def api_rename_vault_item(item_id: str, req: RenameProjectRequest):
    result = await asyncio.to_thread(rename_vault_item, item_id, req.new_name, req.title_only)
    status = result.get("status")
    if status == "not_found":
        raise HTTPException(status_code=404, detail="Media item not found")
    if status == "invalid":
        raise HTTPException(status_code=400, detail="Invalid filename")
    if status == "conflict":
        raise HTTPException(status_code=409, detail="A file with that name already exists in this workspace")
    if status == "locked":
        raise HTTPException(status_code=409, detail="File is currently in use. Pause playback and try again")
    return {"status": "renamed", "item": result["item"]}


@app.delete("/api/vault/project/{project_id}")
async def api_delete_vault_project(project_id: str):
    result = await asyncio.to_thread(delete_vault_project, project_id)
    if result == "not_found":
        raise HTTPException(status_code=404, detail="Project not found")
    if result == "locked":
        raise HTTPException(status_code=409, detail="Some files are open elsewhere. Close them and try again.")
    return {"status": "deleted", "project_id": project_id}


@app.delete("/api/vault/{item_id}")
async def api_delete_vault(item_id: str):
    result = await asyncio.to_thread(delete_vault_item, item_id)
    if result == "not_found":
        raise HTTPException(status_code=404, detail="Item not found in Workspace")
    if result == "locked":
        raise HTTPException(status_code=409, detail="The file is open elsewhere. Close it and try again.")
    return {"status": "deleted", "item_id": item_id}


def _focus_windows_explorer_worker(target_hint: str = "") -> None:
    """Bring a matching (or newest) File Explorer window to the foreground on Windows."""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hint_lower = (target_hint or "").strip().lower()
        sw_restore = 9

        for delay in (0.25, 0.35, 0.5):
            time.sleep(delay)
            matches: List[int] = []
            fallback_hwnds: List[int] = []

            enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

            def _cb(hwnd, _lparam):
                if not user32.IsWindowVisible(hwnd):
                    return True
                cls_buf = ctypes.create_unicode_buffer(64)
                user32.GetClassNameW(hwnd, cls_buf, 64)
                if cls_buf.value != "CabinetWClass":
                    return True
                title_len = user32.GetWindowTextLengthW(hwnd)
                title_buf = ctypes.create_unicode_buffer(title_len + 2)
                user32.GetWindowTextW(hwnd, title_buf, title_len + 2)
                title = (title_buf.value or "").lower()
                fallback_hwnds.append(hwnd)
                if hint_lower and hint_lower in title:
                    matches.append(hwnd)
                return True

            user32.EnumWindows(enum_proc(_cb), 0)
            target_hwnd = matches[0] if matches else (fallback_hwnds[0] if fallback_hwnds else None)
            if target_hwnd:
                fg_hwnd = user32.GetForegroundWindow()
                cur_tid = kernel32.GetCurrentThreadId()
                fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
                if fg_tid and fg_tid != cur_tid:
                    user32.AttachThreadInput(cur_tid, fg_tid, True)
                user32.ShowWindowAsync(target_hwnd, sw_restore)
                user32.BringWindowToTop(target_hwnd)
                user32.SetForegroundWindow(target_hwnd)
                if fg_tid and fg_tid != cur_tid:
                    user32.AttachThreadInput(cur_tid, fg_tid, False)
                return
    except Exception:
        pass


def _open_windows_explorer(args: List[str], target_hint: str = "") -> None:
    """Launch Windows Explorer once and request foreground focus safely."""
    try:
        import ctypes
        ctypes.windll.user32.AllowSetForegroundWindow(-1)
    except Exception:
        pass
    proc = subprocess.Popen(["explorer.exe", *args])
    if isinstance(getattr(proc, "pid", None), int):
        threading.Thread(target=_focus_windows_explorer_worker, args=(target_hint,), daemon=True).start()


@app.post("/api/vault/open-file")
async def api_vault_open_file(req: OpenFileRequest):
    norm_path = os.path.abspath(os.path.normpath(req.file_path))
    if not os.path.exists(norm_path):
        raise HTTPException(status_code=404, detail="File not found")
    if not _path_is_inside(norm_path, [get_storage_root(), OUTPUT_DIR]):
        raise HTTPException(status_code=400, detail="File is outside Workspace")

    if sys.platform == "win32":
        try:
            _open_windows_explorer([f"/select,{norm_path}"], os.path.basename(os.path.dirname(norm_path)))
        except Exception:
            pass

    return {"status": "success", "file": norm_path}


@app.post("/api/vault/open-folder")
async def api_vault_open_folder(payload: Optional[Dict[str, Any]] = None):
    folder_to_open = None
    if payload and isinstance(payload, dict):
        folder_to_open = payload.get("folder")
    if not folder_to_open or not str(folder_to_open).strip():
        folder_to_open = get_storage_root()

    folder_to_open = os.path.abspath(os.path.normpath(str(folder_to_open).strip()))
    if not _path_is_inside(folder_to_open, [get_storage_root(), OUTPUT_DIR]):
        raise HTTPException(status_code=400, detail="Folder is outside Workspace")
    os.makedirs(folder_to_open, exist_ok=True)

    try:
        if sys.platform == "win32":
            _open_windows_explorer([folder_to_open], os.path.basename(folder_to_open))
        elif sys.platform == "darwin":
            subprocess.Popen(["open", folder_to_open])
        else:
            subprocess.Popen(["xdg-open", folder_to_open])
        return {"status": "success", "folder": folder_to_open}
    except Exception as e:
        logger.error(f"Error opening folder {folder_to_open}: {e}")
        raise HTTPException(status_code=500, detail=f"Could not open folder: {e}")


def _browse_folder_dialog() -> str:
    """Blocking native folder picker; runs in a worker thread, never on the event loop."""
    current_root = get_storage_root()
    selected_path = ""
    try:
        py_cmd = (
            "import ctypes, os, sys\n"
            "try:\n"
            "    ctypes.windll.shcore.SetProcessDpiAwareness(2)\n"
            "except Exception:\n"
            "    try:\n"
            "        ctypes.windll.user32.SetProcessDPIAware()\n"
            "    except Exception:\n"
            "        pass\n"
            "import tkinter as tk, tkinter.filedialog as fd\n"
            "root = tk.Tk()\n"
            "root.withdraw()\n"
            "root.wm_attributes('-topmost', 1)\n"
            f"p = fd.askdirectory(initialdir={repr(current_root)}, title='Select Workspace Folder')\n"
            "print(p)\n"
        )
        proc = subprocess.run([sys.executable, "-c", py_cmd], capture_output=True, text=True, timeout=120)
        out = proc.stdout.strip()
        if out and os.path.exists(out):
            selected_path = os.path.abspath(out)
    except Exception as e:
        logger.warning(f"Error in browse folder dialog: {e}")

    return selected_path


@app.post("/api/settings/browse-folder")
async def api_browse_folder():
    selected_path = await asyncio.to_thread(_browse_folder_dialog)
    return {"status": "success" if selected_path else "cancelled", "path": selected_path}


def _system_status_sync() -> Dict[str, Any]:
    has_ffmpeg = bool(shutil.which("ffmpeg") or os.path.exists(r"C:\ffmpeg\bin\ffmpeg.exe"))
    ffmpeg_ver = "Available"
    if has_ffmpeg:
        try:
            res = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, timeout=5)
            first_line = res.stdout.splitlines()[0] if res.stdout else ""
            if "version" in first_line.lower():
                parts = first_line.split()
                ffmpeg_ver = parts[2] if len(parts) > 2 else "Available"
        except Exception:
            ffmpeg_ver = "Available"

    ytdlp_ver = str(getattr(yt_dlp.version, "__version__", "Available"))

    try:
        import cv2
        has_opencv = True
        opencv_ver = f"v{cv2.__version__} Active"
    except Exception:
        has_opencv = False
        opencv_ver = "Inactive"

    curr_storage = get_storage_root()
    storage_writable = is_writable(curr_storage)

    cookie_path = os.path.join(BASE_DIR, "cookies.txt")
    cookie_info = inspect_cookies_file(cookie_path)

    return {
        "status": "success",
        "ffmpeg": has_ffmpeg,
        "ffmpeg_version": ffmpeg_ver,
        "ytdlp": ytdlp_ver,
        "js_runtime": bool(shutil.which("deno")),
        "opencv": has_opencv,
        "opencv_version": opencv_ver,
        "storage": storage_writable,
        "storage_path": curr_storage,
        "cookies": cookie_info,
    }


@app.post("/api/settings/check-system")
async def api_check_system():
    return await asyncio.to_thread(_system_status_sync)


def _mask_key(value: str) -> str:
    """Return a display-only hint instead of the secret itself."""
    key = (value or "").strip()
    if not key:
        return ""
    if len(key) <= 8:
        return "*" * len(key)
    return f"{key[:3]}...{key[-4:]}"


# Settings routes
class SettingsUpdateRequest(BaseModel):
    free_fast_mode: Optional[bool] = None
    fast_partial_default: Optional[bool] = None
    llm_provider: Optional[str] = None
    transcribe_provider: Optional[str] = None
    whisper_device: Optional[str] = None
    clip_language: Optional[str] = None
    studio_background: Optional[str] = None
    nav_layout: Optional[str] = None
    ui_theme: Optional[str] = None
    openai_api_key: Optional[str] = None
    openai_base_url: Optional[str] = None
    openai_model: Optional[str] = None
    antigravity_bin: Optional[str] = None
    antigravity_model: Optional[str] = None
    antigravity_profile: Optional[str] = None
    antigravity_timeout_s: Optional[int] = Field(default=None, ge=10, le=1800)
    gemini_api_key: Optional[str] = None
    groq_api_key: Optional[str] = None
    elevenlabs_api_key: Optional[str] = None
    storage_dir: Optional[str] = None
    migrate_files: Optional[bool] = False
    network_proxy: Optional[str] = None

    @field_validator("openai_api_key", "gemini_api_key", "groq_api_key", "elevenlabs_api_key")
    @classmethod
    def _check_secret(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if "\n" in cleaned or "\r" in cleaned:
            raise ValueError("API keys cannot contain line breaks")
        if len(cleaned) > 512:
            raise ValueError("API key is too long")
        return cleaned

    @field_validator("openai_model", "antigravity_bin", "antigravity_model", "antigravity_profile", "storage_dir")
    @classmethod
    def _check_single_line(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        if "\n" in value or "\r" in value:
            raise ValueError("This value cannot contain line breaks")
        return value.strip()


class OpenAIModelsRequest(BaseModel):
    api_key: str = ""
    base_url: Optional[str] = None


class TestKeyRequest(BaseModel):
    provider: str
    api_key: Optional[str] = None
    base_url: Optional[str] = None


@app.get("/api/settings")
async def api_get_settings():
    cookie_path = os.path.join(BASE_DIR, "cookies.txt")
    cookie_info = inspect_cookies_file(cookie_path)

    try:
        import cv2  # noqa: F401  (imported only to check that OpenCV is installed)
        has_opencv = True
    except Exception:
        has_opencv = False

    has_ffmpeg = bool(shutil.which("ffmpeg") or os.path.exists(r"C:\ffmpeg\bin\ffmpeg.exe"))
    ytdlp_ver = str(getattr(yt_dlp.version, "__version__", "v2025.02.19"))
    curr_storage = get_storage_root()

    from .clipper.antigravity_acp import is_available as is_antigravity_ready

    openai_key = os.getenv("OPENAI_API_KEY", "")
    gemini_key = os.getenv("GEMINI_API_KEY", "")
    groq_key = os.getenv("GROQ_API_KEY", "")
    elevenlabs_key = os.getenv("ELEVENLABS_API_KEY", "")

    return {
        "free_fast_mode": free_fast_mode(),
        "fast_partial_default": default_fast_partial(),
        "llm_provider": os.getenv("LLM_PROVIDER", "").strip().lower(),
        "transcribe_provider": transcribe_provider(),
        "whisper_device": local_whisper_device(),
        "clip_language": clip_language(),
        "studio_background": studio_background(),
        "nav_layout": nav_layout(),
        "ui_theme": ui_theme(),
        # Secrets are never echoed back; only a hint plus a configured flag.
        "openai_api_key": _mask_key(openai_key),
        "openai_api_key_set": bool(openai_key.strip()),
        "has_openai_api_key": bool(openai_key.strip()),
        "openai_base_url": openai_base_url(),
        "openai_model": openai_model(),
        "antigravity_bin": antigravity_bin(),
        "antigravity_model": antigravity_model(),
        "antigravity_profile": antigravity_profile(),
        "antigravity_timeout_s": antigravity_timeout_s(),
        "antigravity_ready": is_antigravity_ready(),
        "gemini_api_key": _mask_key(gemini_key),
        "has_gemini_api_key": bool(gemini_key.strip()),
        "gemini_model": os.getenv("GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL,
        "groq_api_key": _mask_key(groq_key),
        "has_groq_api_key": bool(groq_key.strip()),
        "groq_model": os.getenv("GROQ_WHISPER_MODEL", "whisper-large-v3-turbo"),
        "elevenlabs_api_key": _mask_key(elevenlabs_key),
        "has_elevenlabs_api_key": bool(elevenlabs_key.strip()),
        "elevenlabs_model": elevenlabs_stt_model(),
        "storage_dir": curr_storage,
        "network_proxy": mask_proxy_url(network_proxy()),
        "status": {
            "ffmpeg": has_ffmpeg,
            "ytdlp": ytdlp_ver,
            "js_runtime": bool(shutil.which("deno")),
            "opencv": has_opencv,
            "storage": is_writable(curr_storage),
            "cookies": cookie_info,
        },
    }


@app.post("/api/settings")
async def api_save_settings(req: SettingsUpdateRequest):
    updates = {}
    # Blank means automatic, see llm_provider() in the clipper config.
    if req.llm_provider is not None:
        value = req.llm_provider.strip().lower()
        if value not in ("", "openai", "gemini", "local", "antigravity"):
            raise HTTPException(status_code=400, detail="Unknown clip analysis provider")
        updates["LLM_PROVIDER"] = value
    if req.transcribe_provider is not None:
        value = req.transcribe_provider.strip().lower()
        if value not in ("auto", "youtube", "groq", "gemini", "elevenlabs", "whisper"):
            raise HTTPException(status_code=400, detail="Unknown transcription provider")
        updates["LOCAL_TRANSCRIBE_PROVIDER"] = value
    if req.fast_partial_default is not None:
        updates["FAST_PARTIAL_DEFAULT"] = "1" if req.fast_partial_default else "0"
    if req.free_fast_mode is True:
        updates["FREE_FAST_MODE"] = "1"
        updates["LLM_PROVIDER"] = "local"
        updates["LOCAL_TRANSCRIBE_PROVIDER"] = "youtube"
        updates["FAST_PARTIAL_DEFAULT"] = "1"
    elif req.free_fast_mode is False:
        updates["FREE_FAST_MODE"] = "0"
    elif free_fast_mode():
        next_llm = updates.get("LLM_PROVIDER", os.getenv("LLM_PROVIDER", "").strip().lower())
        next_tx = updates.get("LOCAL_TRANSCRIBE_PROVIDER", transcribe_provider())
        next_fp = updates.get("FAST_PARTIAL_DEFAULT", "1" if default_fast_partial() else "0")
        if next_llm != "local" or next_tx != "youtube" or next_fp != "1":
            updates["FREE_FAST_MODE"] = "0"
    if req.whisper_device is not None:
        device = normalize_whisper_device(req.whisper_device)
        if not device:
            raise HTTPException(status_code=400, detail="Unknown Local Whisper device; use auto, cpu or cuda")
        updates["LOCAL_WHISPER_DEVICE"] = device
    if req.clip_language is not None:
        normalized_lang = normalize_clip_language(req.clip_language)
        if not normalized_lang:
            raise HTTPException(status_code=400, detail="Unsupported clip language; use 'id' or 'en'")
        updates["CLIP_OUTPUT_LANGUAGE"] = normalized_lang
    if req.studio_background is not None:
        normalized_bg = normalize_studio_background(req.studio_background)
        if not normalized_bg:
            raise HTTPException(status_code=400, detail="Unsupported studio background preset")
        updates["STUDIO_BACKGROUND"] = normalized_bg
    if req.nav_layout is not None:
        normalized_nav = normalize_nav_layout(req.nav_layout)
        if not normalized_nav:
            raise HTTPException(status_code=400, detail="Unsupported navigation layout")
        updates["LUNA_NAV_LAYOUT"] = normalized_nav
    if req.ui_theme is not None:
        normalized_theme = normalize_ui_theme(req.ui_theme)
        if not normalized_theme:
            raise HTTPException(status_code=400, detail="Unsupported UI theme")
        updates["LUNA_UI_THEME"] = normalized_theme
    if req.openai_base_url is not None and req.openai_base_url.strip():
        if not req.openai_base_url.strip().startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="Base URL must start with http:// or https://")
    if req.antigravity_profile is not None:
        from .clipper.antigravity_acp import normalize_profile
        try:
            updates["ANTIGRAVITY_PROFILE"] = normalize_profile(req.antigravity_profile)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    for env_key, value in (
        ("OPENAI_BASE_URL", req.openai_base_url),
        ("OPENAI_MODEL", req.openai_model),
        ("ANTIGRAVITY_BIN", req.antigravity_bin),
        ("ANTIGRAVITY_MODEL", req.antigravity_model),
    ):
        if value is not None:
            updates[env_key] = value.strip()
    if req.antigravity_timeout_s is not None:
        updates["ANTIGRAVITY_TIMEOUT_S"] = str(req.antigravity_timeout_s)
    # A blank secret means "keep the stored one", and so does re-submitting the masked
    # hint: the UI only ever receives a mask, so echoing it back must not destroy a key.
    for env_key, value in (
        ("OPENAI_API_KEY", req.openai_api_key),
        ("GEMINI_API_KEY", req.gemini_api_key),
        ("GROQ_API_KEY", req.groq_api_key),
        ("ELEVENLABS_API_KEY", req.elevenlabs_api_key),
    ):
        if value and value.strip() != _mask_key(os.getenv(env_key, "")):
            updates[env_key] = value.strip()

    if req.network_proxy is not None and req.network_proxy.strip() != mask_proxy_url(network_proxy()):
        proxy = normalize_proxy_url(req.network_proxy)
        if proxy is None:
            raise HTTPException(
                status_code=400,
                detail="Proxy must look like http://host:port or socks5h://user:pass@host:port",
            )
        if f":{PROXY_PASSWORD_MASK}@" in proxy:
            # The masked URL was edited; saving it would replace the password with asterisks.
            raise HTTPException(status_code=400, detail="Type the proxy password again to change the proxy")
        updates["LUNA_PROXY"] = proxy

    migrated_info = None
    if req.storage_dir is not None and req.storage_dir.strip():
        norm_dir = os.path.abspath(req.storage_dir.strip())
        if not await asyncio.to_thread(is_writable, norm_dir):
            raise HTTPException(status_code=400, detail="Storage directory is inaccessible or not writable.")

        old_dir = get_storage_root()
        if req.migrate_files and os.path.abspath(old_dir) != os.path.abspath(norm_dir):
            from . import storage_manager
            try:
                # Copying gigabytes on the event loop froze every other request.
                migrated_info = await asyncio.to_thread(storage_manager.migrate_storage, old_dir, norm_dir)
            except Exception as e:
                logger.error(f"Error migrating storage: {e}")
                raise HTTPException(status_code=500, detail=f"Could not move files: {e}")

        updates["MEDIA_STORAGE_DIR"] = norm_dir
        os.environ["MEDIA_STORAGE_DIR"] = norm_dir
        invalidate_storage_root_cache()

    try:
        _update_env_file(updates)
    except OSError as e:
        # Read-only mount or wrong ownership: report it instead of a bare traceback.
        raise HTTPException(status_code=500, detail=f"Could not write .env: {e}")
    return {
        "status": "saved",
        "storage_dir": get_storage_root(),
        "migrated": migrated_info,
        "stats": await asyncio.to_thread(get_storage_stats),
    }


_ENV_LOCK = threading.Lock()


def _update_env_file(updates: dict):
    """Serialize .env read-modify-write; two Settings saves used to clobber each other."""
    with _ENV_LOCK:
        _update_env_file_locked(updates)


def _update_env_file_locked(updates: dict):
    for key, value in updates.items():
        text = str(value)
        if "\n" in text or "\r" in text:
            # An embedded newline would append arbitrary KEY=value lines to .env.
            raise ValueError(f"Value for {key} cannot contain line breaks")

    env_path = os.path.join(BASE_DIR, ".env")
    lines = []
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            lines = f.readlines()

    updated_keys = set()
    new_lines = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k, _ = stripped.split("=", 1)
            k = k.strip()
            if k in updates:
                new_lines.append(f"{k}={updates[k]}\n")
                updated_keys.add(k)
                os.environ[k] = str(updates[k])
                continue
        if not line.endswith("\n"):
            line += "\n"
        new_lines.append(line)

    for k, v in updates.items():
        if k not in updated_keys:
            if new_lines and not new_lines[-1].endswith("\n"):
                new_lines[-1] += "\n"
            new_lines.append(f"{k}={v}\n")
            os.environ[k] = str(v)

    _write_text_compat(env_path, "".join(new_lines))


def _try_atomic_write(path: str, text: str) -> bool:
    """Stage the text next to the target and rename it. False when the filesystem says no."""
    tmp_path = f"{path}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if os.name != "nt":
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
        os.replace(tmp_path, path)
        return True
    except OSError:
        return False
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _write_text_compat(path: str, text: str) -> None:
    """Write text, atomically when possible and through the file when not.

    Two Docker cases break the tidy "temp file + rename" pattern:
      * .env / cookies.txt are single-file bind mounts, where rename fails with EBUSY;
      * the mounted app directory may be owned by a different uid than the container
        user (compose overrides user with LUNA_UID), so creating a temp file there is
        denied even though the file itself is writable.
    Fall back to truncating the file in place, which only needs write access to it.
    """
    directory = os.path.dirname(os.path.abspath(path)) or "."
    if os.access(directory, os.W_OK) and _try_atomic_write(path, text):
        return

    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


@app.post("/api/settings/openai-models")
async def api_openai_models(req: OpenAIModelsRequest):
    key = req.api_key.strip()
    base_url = (req.base_url or "").strip().rstrip("/") or DEFAULT_OPENAI_BASE_URL
    # Without a typed key, fall back to the saved one, but only for the saved base URL,
    # so a request can never send the saved key to an address it chose.
    if not key and base_url == openai_base_url().rstrip("/"):
        key = os.getenv("OPENAI_API_KEY", "").strip()
    if not key or not base_url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="API key and an http(s) base URL are required")
    try:
        resp = await asyncio.to_thread(
            requests.get, f"{base_url}/models", headers={"Authorization": f"Bearer {key}"}, timeout=8
        )
        resp.raise_for_status()
        ids = [m["id"] for m in resp.json()["data"]]
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Could not list models: {type(e).__name__}")
    # Clip analysis needs a chat model, and these name patterns can never be one.
    return {"models": sorted(i for i in ids if not re.search(r"embedding|whisper|tts|transcribe", i, re.I))}


@app.post("/api/settings/test-key")
async def api_test_key(req: TestKeyRequest):
    provider = req.provider.lower()
    env_key = {
        "openai": "OPENAI_API_KEY",
        "gemini": "GEMINI_API_KEY",
        "groq": "GROQ_API_KEY",
        "elevenlabs": "ELEVENLABS_API_KEY",
    }.get(provider)
    if not env_key:
        return {"valid": False, "message": "Unknown provider"}
    # An empty request means test the configured key without returning it to the browser.
    key = (req.api_key or "").strip() or os.getenv(env_key, "").strip()
    if not key:
        return {"valid": False, "message": "No API key is configured"}

    if provider == "openai":
        base_url = (req.base_url or "").strip().rstrip("/") or DEFAULT_OPENAI_BASE_URL
        if not base_url.startswith(("http://", "https://")):
            return {"valid": False, "message": "Base URL must start with http(s)://"}
        # Same rule as the model list: the saved key only goes to the saved base URL.
        if not (req.api_key or "").strip() and base_url != openai_base_url().rstrip("/"):
            return {"valid": False, "message": "Enter the key to test it against this base URL"}
        try:
            resp = await asyncio.to_thread(
                requests.get,
                f"{base_url}/models",
                headers={"Authorization": f"Bearer {key}"},
                timeout=8,
            )
            if resp.status_code == 200:
                return {"valid": True, "message": "200 OK"}
            return {"valid": False, "message": f"{resp.status_code} Error"}
        except Exception as e:
            return {"valid": False, "message": str(e)[:40]}

    if provider == "gemini":
        try:
            # Header auth: a key in the query string ends up in proxy/access logs.
            resp = await asyncio.to_thread(
                requests.get,
                "https://generativelanguage.googleapis.com/v1beta/models",
                headers={"x-goog-api-key": key},
                timeout=8,
            )
            if resp.status_code == 200:
                return {"valid": True, "message": "200 OK"}
            else:
                return {"valid": False, "message": f"{resp.status_code} Error"}
        except Exception as e:
            return {"valid": False, "message": str(e)[:40]}

    elif provider == "groq":
        try:
            resp = await asyncio.to_thread(
                requests.get,
                "https://api.groq.com/openai/v1/models",
                headers={"Authorization": f"Bearer {key}"},
                timeout=8,
            )
            if resp.status_code == 200:
                return {"valid": True, "message": "200 OK"}
            else:
                return {"valid": False, "message": f"{resp.status_code} Error"}
        except Exception as e:
            return {"valid": False, "message": str(e)[:40]}

    elif provider == "elevenlabs":
        try:
            resp = await asyncio.to_thread(
                requests.get,
                f"{elevenlabs_base_url()}/v1/models",
                headers={"xi-api-key": key},
                timeout=8,
            )
            if resp.status_code == 200:
                return {"valid": True, "message": "200 OK"}
            # A key scoped to speech_to_text only cannot read /v1/models, but it is a real key.
            if resp.status_code == 401 and _elevenlabs_error_status(resp) == "missing_permissions":
                return {"valid": True, "message": "Key OK (scoped)"}
            return {"valid": False, "message": f"{resp.status_code} Error"}
        except Exception as e:
            return {"valid": False, "message": str(e)[:40]}

    return {"valid": False, "message": "Unknown provider"}


def _elevenlabs_error_status(resp) -> str:
    try:
        detail = resp.json().get("detail")
    except (ValueError, AttributeError):
        return ""
    return str(detail.get("status") or "") if isinstance(detail, dict) else ""


class CookieUploadRequest(BaseModel):
    filename: Optional[str] = "cookies.txt"
    content: str

    @field_validator("content")
    @classmethod
    def _check_content(cls, value: str) -> str:
        if len(value.encode("utf-8", errors="ignore")) > 5 * 1024 * 1024:
            raise ValueError("Cookie file is too large (max 5 MB)")
        if "\x00" in value:
            raise ValueError("Cookie file contains binary data")
        return value


@app.post("/api/settings/upload-cookies")
async def api_upload_cookies(req: CookieUploadRequest):
    cookie_path = os.path.join(BASE_DIR, "cookies.txt")
    try:
        _write_text_compat(cookie_path, req.content)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"Could not write cookies.txt: {e}")
    cookie_info = inspect_cookies_file(cookie_path)
    return {
        "status": "uploaded",
        "filename": req.filename or "cookies.txt",
        "size": cookie_info["size"],
        "cookies": cookie_info,
    }


@app.delete("/api/settings/cookies")
async def api_delete_cookies():
    cookie_path = os.path.join(BASE_DIR, "cookies.txt")
    if os.path.exists(cookie_path):
        try:
            os.remove(cookie_path)
        except OSError as e:
            # Single-file Docker bind mounts fail os.remove with EBUSY; truncate in place instead.
            try:
                _write_text_compat(cookie_path, "")
            except OSError:
                raise HTTPException(status_code=500, detail=f"Could not clear cookies.txt: {e}") from e
    return {"status": "deleted", "cookies": inspect_cookies_file(cookie_path)}


_update_lock = threading.Lock()
_update_state: Dict[str, Any] = {
    "status": "idle",
    "stage": "",
    "message": "",
    "error": None,
    "updated_sha": "",
    "updated_short_sha": "",
    "updated_at": 0.0,
}


def _has_active_processing_jobs() -> bool:
    for j in jobs.values():
        if isinstance(j, dict) and j.get("status") in ("queued", "processing"):
            return True
    return False


class ApplyUpdateRequest(BaseModel):
    target_sha: Optional[str] = None
    target_tag: Optional[str] = None
    auto_restart: bool = True


@app.get("/api/system/check-update")
async def api_check_update(cached: bool = Query(False)):
    try:
        result = await asyncio.to_thread(check_app_updates, BASE_DIR, use_cache=cached)
        result["busy_jobs"] = _has_active_processing_jobs()
        return result
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


@app.get("/api/system/update-status")
async def api_update_status():
    with _update_lock:
        return dict(_update_state)


@app.post("/api/system/apply-update")
async def api_apply_update(req: ApplyUpdateRequest = ApplyUpdateRequest()):
    if _has_active_processing_jobs():
        raise HTTPException(
            status_code=409,
            detail="A download or clip job is currently running. Wait for it to finish or cancel it before updating.",
        )

    clean_target_tag = str(req.target_tag or "").strip()
    initial_msg = f"Downloading Luna {clean_target_tag}..." if clean_target_tag else "Downloading latest update..."

    with _update_lock:
        if _update_state.get("status") in ("updating", "restarting"):
            return dict(_update_state)
        _update_state.update({
            "status": "updating",
            "stage": "downloading",
            "message": initial_msg,
            "error": None,
            "updated_sha": "",
            "updated_short_sha": "",
            "updated_at": time.time(),
        })

    def _set_stage(stage: str, message: str) -> None:
        with _update_lock:
            _update_state["stage"] = stage
            _update_state["message"] = message
            _update_state["updated_at"] = time.time()

    def _run_update_worker() -> None:
        try:
            res = run_app_update(
                BASE_DIR,
                target_sha=req.target_sha,
                target_tag=req.target_tag,
                on_stage=_set_stage,
            )
            if req.auto_restart:
                with _update_lock:
                    _update_state.update({
                        "status": "restarting",
                        "stage": "restarting",
                        "message": "Restarting Luna...",
                        "error": None,
                        "updated_sha": res.get("updated_sha", ""),
                        "updated_short_sha": res.get("updated_short_sha", ""),
                        "updated_at": time.time(),
                    })
                schedule_server_restart(BASE_DIR, delay_sec=1.5)
            else:
                with _update_lock:
                    _update_state.update({
                        "status": "completed",
                        "stage": "completed",
                        "message": "Update complete",
                        "error": None,
                        "updated_sha": res.get("updated_sha", ""),
                        "updated_short_sha": res.get("updated_short_sha", ""),
                        "updated_at": time.time(),
                    })
        except Exception as exc:
            with _update_lock:
                _update_state.update({
                    "status": "error",
                    "stage": "error",
                    "message": str(exc),
                    "error": str(exc),
                    "updated_at": time.time(),
                })

    threading.Thread(target=_run_update_worker, daemon=True).start()
    with _update_lock:
        return dict(_update_state)


from . import studio_service


# --- Luna Studio (AI Clipper & Full Video — Isolated Page & Non-Destructive APIs) ---
@app.get("/studio/{project_id}", response_class=HTMLResponse)
async def studio_page(project_id: str):
    found = studio_service.find_studio_project(project_id)
    if not found:
        return RedirectResponse("/#vault")
    proj, _ = found
    mode = studio_service.get_studio_mode(proj) or "ai_clip"
    is_fv = mode == "full_video"
    ws_name = str(proj.get("workspace_name") or ("Full Video Studio" if is_fv else "AI Clipper Studio"))
    html_path = os.path.join(TEMPLATES_DIR, "studio.html")
    if not os.path.exists(html_path):
        return HTMLResponse("<h1>Studio template not found.</h1>", status_code=404)
    with open(html_path, "r", encoding="utf-8") as f:
        content = (
            f.read()
            .replace("{{ASSET_VERSION}}", _asset_version())
            .replace("{{PROJECT_ID}}", html.escape(project_id, quote=True))
            .replace("{{STUDIO_MODE}}", mode)
            .replace("{{WORKSPACE_NAME}}", html.escape(ws_name))
            .replace("{{LEFT_HEADING}}", "Videos" if is_fv else "AI Clips")
            .replace("{{AI_HIDDEN}}", "hidden" if is_fv else "")
            .replace("{{FV_HIDDEN}}", "" if is_fv else "hidden")
            .replace("{{INIT_ASPECT}}", "16 / 9" if is_fv else "9 / 16")
            .replace("{{INIT_FIT_CLASS}}", "w-full" if is_fv else "h-full")
        )
    return HTMLResponse(content=content, headers=_html_headers())


@app.get("/api/studio/{project_id}")
async def api_studio_load(project_id: str):
    data = await asyncio.to_thread(studio_service.load_studio_project, project_id)
    if not data:
        raise HTTPException(status_code=404, detail="Studio project not found")
    return data


@app.post("/api/studio/{project_id}/save")
async def api_studio_save(project_id: str, request: Request):
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Payload must be an object")
    saved = await asyncio.to_thread(studio_service.save_studio_state, project_id, payload)
    if saved is None:
        raise HTTPException(status_code=404, detail="Studio project not found")
    return {"status": "saved", "state": saved}


@app.post("/api/studio/{project_id}/music")
async def api_studio_upload_music(
    project_id: str,
    request: Request,
    clip_id: str = Query("clip"),
    filename: str = Query("music.mp3"),
):
    display_name = os.path.basename(filename or "music.mp3").strip() or "music.mp3"
    ext = os.path.splitext(display_name)[1].lower()
    if ext in studio_service.VIDEO_FILE_EXTS:
        max_bytes = studio_service.MAX_VIDEO_EXTRACT_BYTES
        limit_msg = "Video file exceeds 250 MB limit for audio extraction"
    elif ext in studio_service.ALLOWED_AUDIO_EXTS:
        max_bytes = studio_service.MAX_AUDIO_BYTES
        limit_msg = "Audio file exceeds 60 MB limit"
    else:
        raise HTTPException(status_code=400, detail=f"Unsupported audio or video format ({ext or 'unknown'})")

    fd, tmp_upload = tempfile.mkstemp(prefix="luna_upload_", suffix=ext)
    total_bytes = 0
    try:
        with os.fdopen(fd, "wb") as tf:
            async for chunk in request.stream():
                if not chunk:
                    continue
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise HTTPException(status_code=413, detail=limit_msg)
                tf.write(chunk)
        result, err = await asyncio.to_thread(
            studio_service.save_studio_music_from_file,
            project_id,
            clip_id,
            display_name,
            tmp_upload,
            total_bytes,
        )
        if err:
            if err == "Project not found":
                code = 404
            elif "exceeds" in err.lower():
                code = 413
            else:
                code = 400
            raise HTTPException(status_code=code, detail=err)
        return result
    finally:
        if tmp_upload and os.path.exists(tmp_upload):
            try:
                os.remove(tmp_upload)
            except OSError:
                pass


@app.post("/api/studio/{project_id}/music/from-sfx")
async def api_studio_music_from_sfx(project_id: str, request: Request):
    from .clipper import branding_assets

    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")

    asset_id = str(payload.get("asset_id") or "").strip()
    if not asset_id:
        raise HTTPException(status_code=400, detail="asset_id is required")
    clip_id = str(payload.get("clip_id") or "").strip() or "clip"

    try:
        src_path = branding_assets.validate_sfx_asset(asset_id)
    except branding_assets.AssetValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except branding_assets.AssetNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    display_name = os.path.basename(src_path)
    for item in branding_assets.list_assets().get("sfx") or []:
        if isinstance(item, dict) and item.get("asset_id") == asset_id:
            cand_name = str(item.get("filename") or "").strip()
            if cand_name:
                display_name = os.path.basename(cand_name)
            break

    ext = os.path.splitext(src_path)[1].lower()
    fd, tmp_path = tempfile.mkstemp(prefix="luna_sfx_", suffix=ext)
    try:
        os.close(fd)
        shutil.copy2(src_path, tmp_path)
        size = os.path.getsize(tmp_path)
        result, err = await asyncio.to_thread(
            studio_service.save_studio_music_from_file,
            project_id,
            clip_id,
            display_name,
            tmp_path,
            size,
        )
        if err:
            if err == "Project not found":
                code = 404
            elif "exceeds" in err.lower():
                code = 413
            else:
                code = 400
            raise HTTPException(status_code=code, detail=err)
        return result
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


@app.get("/api/studio/{project_id}/music/{asset_name}")
async def api_studio_get_music(project_id: str, asset_name: str):
    path = studio_service.get_studio_music_path(project_id, asset_name)
    if not path:
        raise HTTPException(status_code=404, detail="Music file not found")
    return FileResponse(path)


@app.post("/api/studio/{project_id}/export/{clip_id}")
async def api_studio_export(
    project_id: str,
    clip_id: str,
    request: Request,
    prepare: int = Query(0),
):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    out_path, download_name, err = await asyncio.to_thread(
        studio_service.export_studio_clip, project_id, clip_id, payload
    )
    if err or not out_path or not download_name:
        code = 404 if err in ("Project not found", "Clip not found") else 500
        raise HTTPException(status_code=code, detail=err or "Export failed")
    if prepare:
        from urllib.parse import quote
        return {
            "ok": True,
            "filename": download_name,
            "downloadUrl": f"/api/studio/{quote(project_id, safe='')}/download-export/{quote(download_name, safe='')}",
        }
    return FileResponse(out_path, media_type="video/mp4", filename=download_name)


@app.get("/api/studio/{project_id}/download-export/{filename}")
async def api_studio_download_export(project_id: str, filename: str):
    path = studio_service.get_studio_export_path(project_id, filename)
    if not path:
        raise HTTPException(status_code=404, detail="Exported video file not found")
    safe_name = os.path.basename(path)
    return FileResponse(
        path,
        media_type="video/mp4",
        filename=safe_name,
        content_disposition_type="attachment",
    )


@app.post("/api/studio/{project_id}/jobs/{clip_id}")
async def api_studio_start_job(project_id: str, clip_id: str, request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if not await asyncio.to_thread(studio_service.find_studio_project, project_id):
        raise HTTPException(status_code=404, detail="Project not found")
    mode = str(body.get("mode") or "download").strip().lower()
    payload = body.get("payload") if isinstance(body.get("payload"), dict) else body
    return studio_service.start_studio_render_job(project_id, clip_id, mode, payload)


@app.get("/api/studio/jobs/{job_id}")
async def api_studio_get_job(job_id: str):
    rec = studio_service.get_studio_render_job(job_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Render job not found")
    return rec


@app.post("/api/studio/jobs/{job_id}/cancel")
async def api_studio_cancel_job(job_id: str):
    ok = studio_service.cancel_studio_render_job(job_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Render job not found")
    return {"ok": True, "status": "cancelled"}


@app.post("/api/studio/{project_id}/prerender/{clip_id}")
async def api_studio_start_prerender(project_id: str, clip_id: str, request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    payload = body.get("payload") if isinstance(body.get("payload"), dict) else body
    return await asyncio.to_thread(studio_service.start_studio_prerender, project_id, clip_id, payload)


@app.post("/api/studio/{project_id}/prerender/{clip_id}/cancel")
async def api_studio_cancel_prerender(project_id: str, clip_id: str):
    stopped = studio_service.cancel_studio_prerender(project_id, clip_id)
    return {"ok": True, "stopped": stopped}


@app.post("/api/studio/{project_id}/detect-silence/{clip_id}")
async def api_studio_detect_silence(project_id: str, clip_id: str, request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    payload = body.get("payload") if isinstance(body.get("payload"), dict) else body
    result, err = await asyncio.to_thread(
        studio_service.detect_studio_silence, project_id, clip_id, payload
    )
    if err or not result:
        code = 404 if err in ("Project not found", "Clip not found") else 400
        raise HTTPException(status_code=code, detail=err or "Silence detection failed")
    return result


@app.get("/api/studio/{project_id}/filmstrip/{clip_id}")
async def api_studio_filmstrip(project_id: str, clip_id: str):
    result, err = await asyncio.to_thread(
        studio_service.get_or_build_studio_filmstrip, project_id, clip_id
    )
    if err or not result:
        code = 404 if err in ("Project not found", "Clip not found") else 500
        raise HTTPException(status_code=code, detail=err or "Filmstrip unavailable")
    return result


@app.get("/api/studio/{project_id}/cache/{filename}")
async def api_studio_cache_file(project_id: str, filename: str):
    path = studio_service.get_studio_cache_path(project_id, filename)
    if not path:
        raise HTTPException(status_code=404, detail="Cached artifact not found")
    return FileResponse(
        path,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.post("/api/studio/{project_id}/export-workspace/{clip_id}")
async def api_studio_export_workspace(project_id: str, clip_id: str, request: Request):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    result, err = await asyncio.to_thread(
        studio_service.export_studio_clip_to_workspace, project_id, clip_id, payload
    )
    if err or not result:
        code = 404 if err in ("Project not found", "Clip not found") else 500
        raise HTTPException(status_code=code, detail=err or "Export to workspace failed")
    return result


@app.post("/api/studio/{project_id}/extract-audio/{clip_id}")
async def api_studio_extract_audio(project_id: str, clip_id: str, request: Request):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    out_path, download_name, err = await asyncio.to_thread(
        studio_service.extract_studio_audio, project_id, clip_id, payload
    )
    if err or not out_path or not download_name:
        code = 404 if err in ("Project not found", "Clip not found") else (400 if "No active audio" in str(err) else 500)
        raise HTTPException(status_code=code, detail=err or "Audio extraction failed")
    return FileResponse(out_path, media_type="audio/mpeg", filename=download_name)


@app.post("/api/studio/{project_id}/preview-frame/{clip_id}")
async def api_studio_preview_frame(project_id: str, clip_id: str, request: Request):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    jpeg_bytes, err = await asyncio.to_thread(
        studio_service.render_studio_preview_frame, project_id, clip_id, payload
    )
    if err or not jpeg_bytes:
        code = 404 if err in ("Project not found", "Clip not found") else 500
        raise HTTPException(status_code=code, detail=err or "Preview frame render failed")
    return Response(content=jpeg_bytes, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.post("/api/studio/{project_id}/translate/{clip_id}")
async def api_studio_translate_cues(project_id: str, clip_id: str, request: Request):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    target_lang = str(payload.get("targetLang") or payload.get("target_lang") or "id").strip().lower()
    cues = payload.get("cues") if isinstance(payload.get("cues"), list) else []
    res_data, err = await asyncio.to_thread(
        studio_service.translate_studio_cues, project_id, clip_id, target_lang, cues
    )
    if err or res_data is None:
        code = 404 if err in ("Project not found", "Clip not found") else 400
        raise HTTPException(status_code=code, detail=err or "Translation failed")
    return res_data


@app.post("/api/studio/{project_id}/export-batch/{clip_id}")
async def api_studio_export_batch(project_id: str, clip_id: str, request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    ratios = body.get("ratios") if isinstance(body.get("ratios"), list) else ["9:16"]
    edit_payload = body.get("payload") if isinstance(body.get("payload"), dict) else body
    res_data = await asyncio.to_thread(
        studio_service.export_studio_batch, project_id, clip_id, edit_payload, ratios
    )
    if not isinstance(res_data, dict):
        raise HTTPException(status_code=500, detail="Batch export failed")
    err_msg = res_data.get("error")
    if err_msg and not res_data.get("exports"):
        code = 404 if err_msg in ("Project not found", "Clip not found") else 500
        raise HTTPException(status_code=code, detail=str(err_msg))
    return res_data


# Old job folders are temporary crash leftovers: Media Vault owns saved files, so default TTL is 24h.
try:
    _env_days = os.getenv("LUNA_JOB_RETENTION_DAYS", "").strip()
    if _env_days:
        cleanup_expired_jobs(max_age_days=int(_env_days))
    else:
        cleanup_expired_jobs(max_age_hours=float(os.getenv("LUNA_JOB_RETENTION_HOURS", "24")))
    prune_video_cache()
except Exception as _cleanup_err:  # pragma: no cover - best effort at startup
    logger.warning(f"Could not clean old job folders or source cache: {_cleanup_err}")

