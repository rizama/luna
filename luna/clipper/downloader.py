# SPDX-License-Identifier: MIT
# This file is part of Luna's clip pipeline. See luna/clipper/LICENSE and
# THIRD_PARTY_NOTICES.md for the upstream notice.

"""Local YouTube download via yt-dlp.

Returns a local mp4 path so the rest of the local pipeline can read it
directly off disk.
"""
import copy
import json
import os
import re
import subprocess
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
from typing import Callable, Dict, List, Optional, Set, Tuple

from ..cookies import run_ydl_with_cookie_fallback, youtube_cookie_file
from .config import ROOT_DIR, is_socks_proxy, local_output_dir
from .fast_http import create_youtube_dl

SHARED_VIDEO_CACHE_MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB
SHARED_VIDEO_CACHE_MAX_AGE_HOURS = 24.0


def shared_video_cache_dir(base_output_dir: Optional[str] = None) -> str:
    """Return the shared full-video cache directory (output/_cache) reused across jobs."""
    base = base_output_dir or local_output_dir()
    if "=" in str(base) or not str(base).strip():
        base = "output"
    return os.path.join(base, "_cache")


def _is_under_output_dir(target_dir: str, base_output_dir: Optional[str] = None) -> bool:
    try:
        base_abs = os.path.abspath(base_output_dir or local_output_dir())
        tgt_abs = os.path.abspath(target_dir)
        return os.path.commonpath([base_abs, tgt_abs]) == base_abs
    except ValueError:
        return False


def prune_video_cache(
    cache_dir: Optional[str] = None,
    *,
    max_bytes: int = SHARED_VIDEO_CACHE_MAX_BYTES,
    max_age_hours: float = SHARED_VIDEO_CACHE_MAX_AGE_HOURS,
    protect_paths: Optional[Set[str]] = None,
) -> Dict[str, int]:
    """Prune expired (>max_age_hours) and oldest LRU cached source videos above max_bytes."""
    target_dir = cache_dir or shared_video_cache_dir()
    if not os.path.isdir(target_dir):
        return {"removed_files": 0, "freed_bytes": 0, "remaining_bytes": 0}

    protected = {os.path.abspath(p) for p in (protect_paths or set()) if p}
    now = time.time()
    cutoff = now - max(0.0, float(max_age_hours)) * 3600.0
    removed_files = 0
    freed_bytes = 0

    def _safe_unlink(fpath: str) -> int:
        nonlocal removed_files, freed_bytes
        if os.path.abspath(fpath) in protected:
            return 0
        try:
            sz = os.path.getsize(fpath)
            os.remove(fpath)
            removed_files += 1
            freed_bytes += sz
            return sz
        except OSError:
            return 0

    entries: List[Tuple[float, int, str]] = []
    try:
        names = os.listdir(target_dir)
    except OSError:
        return {"removed_files": 0, "freed_bytes": 0, "remaining_bytes": 0}

    for fn in names:
        fpath = os.path.join(target_dir, fn)
        if not os.path.isfile(fpath):
            continue
        try:
            st = os.stat(fpath)
        except OSError:
            continue
        if st.st_mtime < cutoff and os.path.abspath(fpath) not in protected:
            _safe_unlink(fpath)
            continue
        entries.append((st.st_mtime, st.st_size, fpath))

    # LRU eviction: oldest mtime first until remaining size fits within max_bytes
    entries.sort(key=lambda item: item[0])
    total_bytes = sum(sz for _, sz, _ in entries)
    for _mtime, sz, fpath in entries:
        if total_bytes <= max_bytes:
            break
        if os.path.abspath(fpath) in protected:
            continue
        freed = _safe_unlink(fpath)
        total_bytes = max(0, total_bytes - freed)

    if removed_files:
        print(
            f"[download/cache] pruned {removed_files} file(s), freed {freed_bytes / (1024 * 1024):.1f} MB "
            f"(remaining {total_bytes / (1024 * 1024):.1f} MB)",
            flush=True,
        )
    return {
        "removed_files": removed_files,
        "freed_bytes": freed_bytes,
        "remaining_bytes": total_bytes,
    }


def _import_ytdlp():
    try:
        import yt_dlp  # type: ignore
    except ImportError as e:
        raise RuntimeError(
            "yt-dlp is required for --mode local. Install it with:\n"
            "    pip install -r requirements-local.txt"
        ) from e
    return yt_dlp


# Prefer original audio language first, then H.264 for direct full-video downloads so files play everywhere.
YOUTUBE_FORMAT_SORT = ["lang", "res", "vcodec:h264"]

# Clipper and Trimmer re-encode clips to H.264 MP4, so keep original audio language first,
# then target resolution, higher FPS (preserves 60fps gaming), fast HTTPS streams, and healthy
# video bitrate (avoiding `+vbr` ascending sort which can select ultra-low ~176 kbps streams).
CLIPPER_FORMAT_SORT = ["lang", "res", "fps", "proto:https", "vbr"]

# Single source of truth for yt-dlp network tuning across all downloaders:
# 4 concurrent fragments beats 12 under congested links, and dropping forced
# http_chunk_size / 64 KiB buffersize avoids HttpFD stalls when falling back
# from FastHttpFD.
YTDLP_DOWNLOAD_TUNING = {
    "socket_timeout": 15,
    "retries": 5,
    "fragment_retries": 5,
    "concurrent_fragment_downloads": 4,
}

# Prevent FFmpeg HTTP soft-seek from draining gigabytes on ranged partial downloads
# and cap per-request byte chunks + socket I/O stalls on multi-hour YouTube VODs.
SECTION_FFMPEG_INPUT_ARGS = (
    "-short_seek_size", "1",
    "-request_size", "2097152",
    "-reconnect", "1",
    "-reconnect_streamed", "1",
    "-rw_timeout", "15000000",
)
SECTION_DOWNLOAD_WORKERS = 3
_FFMPEG_SUPPORTS_REQUEST_SIZE: Optional[bool] = None


def _section_ffmpeg_input_args() -> List[str]:
    """Return FFmpeg HTTP input flags, omitting -request_size on older FFmpeg builds that reject it."""
    global _FFMPEG_SUPPORTS_REQUEST_SIZE
    if _FFMPEG_SUPPORTS_REQUEST_SIZE is None:
        try:
            pr = subprocess.run(
                ["ffmpeg", "-hide_banner", "-h", "protocol=https"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
            _FFMPEG_SUPPORTS_REQUEST_SIZE = "-request_size" in (pr.stdout or "")
        except Exception:
            _FFMPEG_SUPPORTS_REQUEST_SIZE = True
    if _FFMPEG_SUPPORTS_REQUEST_SIZE:
        return list(SECTION_FFMPEG_INPUT_ARGS)
    return [
        "-short_seek_size", "1",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-rw_timeout", "15000000",
    ]


def _format_for(fmt: str) -> str:
    """Map our '720' / '1080' shorthand to a yt-dlp selector that preserves original audio."""
    try:
        height = int(fmt)
    except ValueError:
        height = 1080
    return (
        f"bestvideo[height<={height}]+bestaudio[format_note*=original]/"
        f"bestvideo[height<={height}]+bestaudio/"
        f"best[height<={height}]/best"
    )


def _extract_youtube_video_id(source: str) -> Optional[str]:
    """Best-effort extraction of a YouTube video id from a URL."""
    parsed = urlparse(source)
    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]

    if host in ("youtu.be", "www.youtu.be"):
        video_id = parsed.path.lstrip("/").split("/", 1)[0]
        return video_id or None

    if "youtube.com" in host:
        if parsed.path.startswith("/watch"):
            qs = parse_qs(parsed.query)
            video_id = qs.get("v", [""])[0]
            return video_id or None
        match = re.search(r"/(?:shorts|embed|live)/([^/?#&]+)", parsed.path)
        if match:
            return match.group(1)

    return None


_KICK_VOD_ID_RE = re.compile(r"/videos/([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})", re.IGNORECASE)


def is_kick_url(source: str) -> bool:
    host = (urlparse(str(source or "").strip()).hostname or "").lower()
    return host == "kick.com" or host.endswith(".kick.com")


def source_cache_id(source: str) -> Optional[str]:
    """Id that names a source's cached files: the YouTube id, or a Kick VOD's UUID.

    yt-dlp names downloads ``source_%(id)s``; reading the id from the URL lets a repeat
    job find them without asking the network first.
    """
    if is_kick_url(source):
        match = _KICK_VOD_ID_RE.search(urlparse(source).path or "")
        return match.group(1).lower() if match else None
    return _extract_youtube_video_id(source)


def _resolve_local_path(source: str) -> Optional[str]:
    """Return a local filesystem path if the input already points at one."""
    parsed = urlparse(source)
    if parsed.scheme == "file":
        raw_path = unquote(parsed.path)
        if os.name == "nt" and re.match(r"^/[A-Za-z]:/", raw_path):
            raw_path = raw_path[1:]
        if parsed.netloc and parsed.netloc not in ("", "localhost"):
            raw_path = f"//{parsed.netloc}{raw_path}"
        candidate = Path(raw_path).expanduser()
        if candidate.exists() and candidate.is_file():
            return str(candidate.resolve())
        raise RuntimeError(f"Local file URL does not exist: {source}")

    if parsed.scheme in ("http", "https"):
        return None

    candidate = Path(source).expanduser()
    if candidate.exists() and candidate.is_file():
        return str(candidate.resolve())

    if any(sep in source for sep in (os.sep, "/")) or source.startswith("~") or source.startswith("."):
        raise RuntimeError(f"Local file path does not exist: {source}")

    return None


def _existing_download(out_dir: str, video_id: str, fmt: str) -> Optional[str]:
    """Return a cached download for this id at the requested height or higher.

    The filename carries the height (``source_<id>_<height>p.ext``), so a
    cached 720p file must not be handed to a job that asked for 1080p.
    """
    stem = f"source_{video_id}"
    for ext in (".mp4", ".mkv", ".webm"):
        exact = os.path.join(out_dir, f"{stem}_{fmt}p{ext}")
        if os.path.exists(exact):
            return exact

    try:
        requested = int(fmt)
    except (TypeError, ValueError):
        requested = 1080

    pattern = re.compile(rf"^{re.escape(stem)}_(\d+)p\.(?:mp4|mkv|webm)$", re.IGNORECASE)
    best: Optional[Tuple[int, str]] = None
    try:
        names = os.listdir(out_dir)
    except OSError:
        return None
    for name in names:
        match = pattern.match(name)
        if not match:
            continue
        height = int(match.group(1))
        # any height at or above the request is safe to reuse; prefer the closest one
        if height >= requested and (best is None or height < best[0]):
            best = (height, os.path.join(out_dir, name))
    return best[1] if best else None


_LAST_DOWNLOAD_INFO_LOCK = threading.Lock()
_LAST_DOWNLOAD_INFO: Dict = {}


def reset_last_download_info() -> None:
    """Forget the previous job's metadata.

    Job dirs and the output folder are reused between runs, so the global would
    otherwise leak the previous video's title into a local-file job.
    """
    global _LAST_DOWNLOAD_INFO
    with _LAST_DOWNLOAD_INFO_LOCK:
        _LAST_DOWNLOAD_INFO = {}


def get_last_download_info() -> Dict:
    """Metadata for the most recent successful remote download of this job.

    Always empty right after reset_last_download_info(); a job that reuses a
    cached file or a local path leaves it empty because no fresh info exists.
    """
    with _LAST_DOWNLOAD_INFO_LOCK:
        return dict(_LAST_DOWNLOAD_INFO)


def _extract_heatmap(info: Dict) -> List[Dict]:
    """Normalize yt-dlp Most Replayed heatmap buckets into [{start, end, value}]."""
    heatmap: List[Dict] = []
    for item in (info.get("heatmap") or []):
        if not isinstance(item, dict):
            continue
        try:
            s = max(0.0, float(item["start_time"]))
            e = float(item["end_time"])
            v = max(0.0, min(1.0, float(item["value"])))
        except (KeyError, TypeError, ValueError):
            continue
        if e > s:
            heatmap.append({"start": round(s, 2), "end": round(e, 2), "value": round(v, 3)})
    heatmap.sort(key=lambda b: b["start"])
    return heatmap


def _extract_chapters(info: Dict) -> List[Dict]:
    """Normalize yt-dlp video chapters into [{start, end, title}] sorted by start time."""
    chapters: List[Dict] = []
    for item in (info.get("chapters") or []):
        if not isinstance(item, dict):
            continue
        title = " ".join(str(item.get("title") or "").split()).strip()[:100]
        if not title:
            continue
        try:
            s = max(0.0, float(item["start_time"]))
            e = float(item["end_time"])
        except (KeyError, TypeError, ValueError):
            continue
        if e > s:
            chapters.append({"start": round(s, 2), "end": round(e, 2), "title": title})
    chapters.sort(key=lambda c: c["start"])
    return chapters[:80]


def _extract_subtitle_tracks(info: Dict) -> Dict[str, Dict[str, Dict[str, str]]]:
    """Extract compact json3/vtt subtitle URL maps from yt-dlp info metadata."""
    out: Dict[str, Dict[str, Dict[str, str]]] = {"manual": {}, "auto": {}}
    for bucket_key, src_key in (("manual", "subtitles"), ("auto", "automatic_captions")):
        raw = info.get(src_key)
        if not isinstance(raw, dict):
            continue
        for lang_code, entries in raw.items():
            if not isinstance(entries, list):
                continue
            fmt_map: Dict[str, str] = {}
            for item in entries:
                if not isinstance(item, dict):
                    continue
                ext = str(item.get("ext") or "").strip().lower()
                url = str(item.get("url") or "").strip()
                if ext in ("json3", "vtt") and url and ext not in fmt_map:
                    fmt_map[ext] = url
            if fmt_map:
                out[bucket_key][str(lang_code).strip()] = fmt_map
    return out


def _populate_download_info(info: Dict) -> Dict:
    """Update _LAST_DOWNLOAD_INFO from an extracted yt-dlp info dictionary."""
    global _LAST_DOWNLOAD_INFO
    populated = {
        "id": info.get("id") or "",
        "title": info.get("title") or "",
        "channel": info.get("uploader") or info.get("channel") or info.get("creator") or "",
        "uploader": info.get("uploader") or "",
        "duration": info.get("duration") or 0,
        "language": str(info.get("language") or "").strip(),
        "heatmap": _extract_heatmap(info),
        "chapters": _extract_chapters(info),
        "categories": [str(c).strip() for c in (info.get("categories") or [])[:5] if str(c).strip()],
        "subtitle_tracks": _extract_subtitle_tracks(info),
        # Stream signals need to know whether this was a livestream and, for Kick, which
        # channel and start time to ask the chat history for.
        "live_status": str(info.get("live_status") or ("was_live" if info.get("was_live") else "")),
        "channel_id": str(info.get("channel_id") or ""),
        "timestamp": info.get("timestamp") or info.get("release_timestamp") or 0,
    }
    with _LAST_DOWNLOAD_INFO_LOCK:
        _LAST_DOWNLOAD_INFO = populated
        return dict(_LAST_DOWNLOAD_INFO)


def _set_last_download_info(populated: Dict) -> Dict:
    """Restore _LAST_DOWNLOAD_INFO from a cached metadata sidecar dictionary."""
    global _LAST_DOWNLOAD_INFO
    with _LAST_DOWNLOAD_INFO_LOCK:
        _LAST_DOWNLOAD_INFO = dict(populated or {})
        return dict(_LAST_DOWNLOAD_INFO)


def _meta_sidecar_path(cache_dir: str, video_id: str) -> str:
    return os.path.join(cache_dir, f"source_{video_id}.meta.json")


def _save_download_info_sidecar(cache_dir: str, populated: Dict) -> Optional[str]:
    """Persist compact video metadata (language, title, duration, heatmap, subtitle_tracks) beside cached MP4."""
    vid = str(populated.get("id") or "").strip()
    if not vid or not cache_dir:
        return None
    try:
        os.makedirs(cache_dir, exist_ok=True)
        path = _meta_sidecar_path(cache_dir, vid)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(populated, fh, ensure_ascii=False)
        os.replace(tmp, path)
        return path
    except OSError:
        return None


def _load_download_info_sidecar(search_dirs: List[str], video_id: str) -> Optional[Dict]:
    """Load persisted metadata sidecar for video_id from candidate cache directories."""
    if not video_id:
        return None
    seen: Set[str] = set()
    for d in search_dirs:
        if not d:
            continue
        norm = os.path.abspath(d)
        if norm in seen or not os.path.isdir(norm):
            continue
        seen.add(norm)
        cand = _meta_sidecar_path(norm, video_id)
        if not os.path.isfile(cand):
            continue
        try:
            with open(cand, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and str(data.get("id") or "") == video_id:
                try:
                    os.utime(cand, None)
                except OSError:
                    pass
                return data
        except (OSError, ValueError, TypeError):
            continue
    return None


def _touch_cached_transcript_sidecars(cache_dir: str, media_path: str) -> None:
    """Keep matching .srt / .words.json caches at least as fresh as LRU-touched source videos."""
    if not cache_dir or not os.path.isdir(cache_dir):
        return
    stem = Path(media_path).stem
    prefix = f"{stem}."
    try:
        for fn in os.listdir(cache_dir):
            if fn.startswith(prefix) and (fn.endswith(".srt") or fn.endswith(".words.json")):
                try:
                    os.utime(os.path.join(cache_dir, fn), None)
                except OSError:
                    pass
    except OSError:
        pass


def _normalize_playlist_info(info: Dict) -> Dict:
    if info.get("_type") == "playlist":
        entries = [entry for entry in (info.get("entries") or []) if entry]
        if not entries:
            raise RuntimeError("Playlist URLs are not supported. Paste a single video link.")
        return entries[0]
    return info


def _apply_clip_cookie_opt(ydl_opts: Dict) -> None:
    cookie_file = youtube_cookie_file(os.path.join(ROOT_DIR, "cookies.txt"))
    if cookie_file:
        ydl_opts["cookiefile"] = cookie_file


class ActiveLivestreamError(RuntimeError):
    """Raised when a URL points to an active or upcoming livestream."""


def is_active_livestream_info(info: Optional[Dict]) -> bool:
    """Return True only when a stream is live now or upcoming (never finished VODs)."""
    if not isinstance(info, dict):
        return False
    if info.get("is_live") is True:
        return True
    live_status = str(info.get("live_status") or "").strip().lower()
    return live_status in ("is_live", "is_upcoming")


def raise_if_active_livestream(info: Optional[Dict]) -> None:
    """Abort downloads cleanly when a livestream has not finished yet."""
    if not is_active_livestream_info(info):
        return
    live_status = str((info or {}).get("live_status") or "").strip().lower()
    if live_status == "is_upcoming":
        raise ActiveLivestreamError(
            "This livestream or premiere has not started yet. "
            "Wait until it finishes, then try again."
        )
    raise ActiveLivestreamError(
        "This livestream is still in progress. "
        "Wait until the stream finishes before downloading or clipping."
    )


def reject_active_livestream_filter(info: Dict, *, incomplete: bool = False) -> Optional[str]:
    """yt-dlp match_filter callback that rejects ongoing or upcoming livestreams."""
    raise_if_active_livestream(info)
    return None


def download_youtube_local(
    video_url: str,
    fmt: str = "1080",
    out_dir: Optional[str] = None,
    progress_hook: Optional[Callable] = None,
) -> str:
    """Download a remote URL or return a local file path unchanged.

    Metadata is exposed through get_last_download_info() and is reset at the
    start of every call, including the local-file early return, so it always
    belongs to this job and never to the one before it.
    """
    reset_last_download_info()
    local_path = _resolve_local_path(video_url)
    if local_path:
        print(f"[download/local] using local file: {local_path}", flush=True)
        return local_path

    yt_dlp = _import_ytdlp()
    raw_out_dir = out_dir or local_output_dir()
    if "=" in str(raw_out_dir) or not str(raw_out_dir).strip():
        raw_out_dir = "output"

    # Full-video downloads targeting Luna's output/ tree go into shared output/_cache/
    # so repeat runs on the same video reuse the cached source instead of re-downloading.
    use_shared_cache = out_dir is None or _is_under_output_dir(raw_out_dir)
    download_dir = shared_video_cache_dir() if use_shared_cache else raw_out_dir
    os.makedirs(download_dir, exist_ok=True)

    video_id = source_cache_id(video_url)
    if video_id:
        cached = _existing_download(download_dir, video_id, fmt)
        if not cached and download_dir != raw_out_dir and os.path.isdir(raw_out_dir):
            cached = _existing_download(raw_out_dir, video_id, fmt)
        if cached:
            try:
                os.utime(cached, None)
            except OSError:
                pass
            _touch_cached_transcript_sidecars(os.path.dirname(cached), cached)
            restored = _load_download_info_sidecar(
                [download_dir, raw_out_dir, os.path.dirname(cached)],
                video_id,
            )
            if restored:
                _set_last_download_info(restored)
            print(f"[download/local] reusing cached download: {cached}", flush=True)
            return cached

    is_instagram = "instagram.com" in video_url.lower() or "instagr.am" in video_url.lower()
    print(f"[download/local] {video_url} @ {fmt}p -> {download_dir}/", flush=True)
    ydl_opts = {
        "format": "bv*+ba/b" if is_instagram else _format_for(fmt),
        "format_sort": CLIPPER_FORMAT_SORT,
        "outtmpl": os.path.join(download_dir, f"source_%(id)s_{fmt}p.%(ext)s"),
        "merge_output_format": "mp4",
        # Warnings stay on: they are the only sign that the JS challenge failed and YouTube throttled the download.
        "quiet": True,
        "noprogress": False,
        "noplaylist": True,
        "playlist_items": "1",
        "match_filter": reject_active_livestream_filter,
        **YTDLP_DOWNLOAD_TUNING,
    }
    _apply_clip_cookie_opt(ydl_opts)
    if progress_hook:
        ydl_opts["progress_hooks"] = [progress_hook]

    def _run_dl(cur_opts: Dict) -> Tuple[Optional[str], str]:
        with create_youtube_dl(cur_opts, ytdlp_mod=yt_dlp) as ydl:
            info = _normalize_playlist_info(ydl.extract_info(video_url, download=True))
            populated = _populate_download_info(info)
            saved_sidecar = _save_download_info_sidecar(download_dir, populated)
            # prepare_filename can disagree with where yt-dlp actually wrote the
            # merged file; trust requested_downloads when it points at a real file.
            requested = info.get("requested_downloads") or []
            dl_path = ""
            if requested and isinstance(requested[0], dict):
                dl_path = str(requested[0].get("filepath") or "")
            if not dl_path or not os.path.exists(dl_path):
                dl_path = ydl.prepare_filename(info)
            # merge_output_format may rename the extension after merge
            if not os.path.exists(dl_path):
                stem, _ = os.path.splitext(dl_path)
                for ext in (".mp4", ".mkv", ".webm"):
                    if os.path.exists(stem + ext):
                        dl_path = stem + ext
                        break
            return saved_sidecar, dl_path

    sidecar_path, path = run_ydl_with_cookie_fallback(ydl_opts, _run_dl)

    if use_shared_cache and path and os.path.exists(path):
        protected = {os.path.abspath(path)}
        if sidecar_path:
            protected.add(os.path.abspath(sidecar_path))
        prune_video_cache(download_dir, protect_paths=protected)

    print(f"[download/local] ready: {path}", flush=True)
    return path


def probe_youtube_metadata(video_url: str) -> Dict:
    """Fetch metadata (duration, title, channel, Most Replayed heatmap) without downloading video."""
    local_path = _resolve_local_path(video_url)
    if local_path:
        return {
            "id": "",
            "title": Path(local_path).stem,
            "channel": "",
            "duration": 0,
            "heatmap": [],
            "chapters": [],
            "categories": [],
        }

    yt_dlp = _import_ytdlp()
    ydl_opts = {
        "skip_download": True,
        "quiet": True,
        "noplaylist": True,
        "playlist_items": "1",
        **YTDLP_DOWNLOAD_TUNING,
    }
    _apply_clip_cookie_opt(ydl_opts)
    def _probe(cur_opts: Dict) -> Dict:
        with create_youtube_dl(cur_opts, ytdlp_mod=yt_dlp) as ydl:
            info = _normalize_playlist_info(ydl.extract_info(video_url, download=False))
            raise_if_active_livestream(info)
            populated = _populate_download_info(info)
            _save_download_info_sidecar(shared_video_cache_dir(), populated)
            return populated

    return run_ydl_with_cookie_fallback(ydl_opts, _probe)


def download_audio_only(
    video_url: str,
    out_dir: Optional[str] = None,
    progress_hook: Optional[Callable] = None,
    *,
    low_bitrate: bool = False,
) -> str:
    """Download original-language audio stream only for fast transcription or acoustic scoring."""
    local_path = _resolve_local_path(video_url)
    if local_path:
        return local_path

    yt_dlp = _import_ytdlp()
    out_dir = out_dir or local_output_dir()
    if "=" in str(out_dir) or not str(out_dir).strip():
        out_dir = "output"
    os.makedirs(out_dir, exist_ok=True)

    video_id = source_cache_id(video_url)
    if video_id:
        for ext in (".m4a", ".webm", ".opus", ".ogg", ".mp3", ".mp4"):
            cand = os.path.join(out_dir, f"source_{video_id}_audio{ext}")
            if os.path.exists(cand) and os.path.getsize(cand) > 0:
                try:
                    os.utime(cand, None)  # the shared cache evicts the oldest files first
                except OSError:
                    pass
                _touch_cached_transcript_sidecars(out_dir, cand)
                print(f"[download/audio] reusing cached audio: {cand}", flush=True)
                return cand
        cached_vid = _existing_download(out_dir, video_id, "360")
        if cached_vid:
            return cached_vid

    if is_kick_url(video_url):
        # Every Kick variant carries video, so the smallest one is the cheapest way to get the audio.
        audio_fmt = "bestaudio/worst"
    elif low_bitrate:
        audio_fmt = "bestaudio[abr<=70]/worstaudio/bestaudio"
    else:
        audio_fmt = "bestaudio[format_note*=original]/bestaudio/best"
    ydl_opts = {
        "format": audio_fmt,
        "format_sort": CLIPPER_FORMAT_SORT,
        "outtmpl": os.path.join(out_dir, "source_%(id)s_audio.%(ext)s"),
        "quiet": True,
        "noprogress": False,
        "noplaylist": True,
        "playlist_items": "1",
        "match_filter": reject_active_livestream_filter,
        **YTDLP_DOWNLOAD_TUNING,
    }
    _apply_clip_cookie_opt(ydl_opts)
    if progress_hook:
        ydl_opts["progress_hooks"] = [progress_hook]

    print(f"[download/audio] fetching audio stream -> {out_dir}/", flush=True)
    def _run_audio(cur_opts: Dict) -> str:
        with create_youtube_dl(cur_opts, ytdlp_mod=yt_dlp) as ydl:
            info = _normalize_playlist_info(ydl.extract_info(video_url, download=True))
            _populate_download_info(info)
            requested = info.get("requested_downloads") or []
            dl_path = str(requested[0].get("filepath") or "") if requested and isinstance(requested[0], dict) else ""
            if not dl_path or not os.path.exists(dl_path):
                dl_path = ydl.prepare_filename(info)
            if not os.path.exists(dl_path) and video_id:
                for ext in (".m4a", ".webm", ".opus", ".ogg", ".mp3", ".mp4"):
                    cand = os.path.join(out_dir, f"source_{video_id}_audio{ext}")
                    if os.path.exists(cand):
                        dl_path = cand
                        break
            return dl_path

    try:
        return run_ydl_with_cookie_fallback(ydl_opts, _run_audio)
    except Exception as err:
        err_msg = str(err)
        if isinstance(err, ActiveLivestreamError) or "CANCELLED_BY_USER" in err_msg:
            raise
        if low_bitrate:
            fallback_fmt = "bestaudio[ext=m4a]/bestaudio[format_note*=original]/bestaudio/best"
            label = "low-bitrate audio"
        elif "403" in err_msg or "forbidden" in err_msg.lower():
            fallback_fmt = "bestaudio[ext=m4a]/bestaudio/best"
            label = "audio stream"
        else:
            raise
        print(f"[download/audio] {label} failed ({err}), retrying with fallback m4a/bestaudio", flush=True)
        fallback_opts = {**ydl_opts, "format": fallback_fmt}
        return run_ydl_with_cookie_fallback(fallback_opts, _run_audio)


def merge_clip_ranges(
    segments: List[Tuple[float, float]],
    duration: float = 0.0,
    padding: float = 6.0,
    merge_gap: float = 10.0,
) -> List[Tuple[float, float]]:
    """Pad [start, end] spans and merge close ranges to minimize section downloads."""
    padded: List[Tuple[float, float]] = []
    for raw_s, raw_e in segments:
        s = max(0.0, float(raw_s) - padding)
        e = float(raw_e) + padding
        if duration and duration > 0:
            e = min(duration, e)
        if e > s + 0.5:
            padded.append((round(s, 2), round(e, 2)))
    padded.sort(key=lambda r: r[0])

    merged: List[Tuple[float, float]] = []
    for s, e in padded:
        if merged and s <= merged[-1][1] + merge_gap:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged


def _read_pcm_envelope(media_path: str, start_s: float, dur_s: float, rate: int = 500):
    """Extract low-rate mono amplitude envelope using FFmpeg for fast cross-correlation sync."""
    import numpy as np  # type: ignore

    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    if start_s > 0:
        cmd.extend(["-ss", f"{start_s:.3f}"])
    cmd.extend([
        "-t", f"{max(1.0, dur_s):.3f}",
        "-i", media_path,
        "-vn", "-ac", "1", "-ar", str(rate),
        "-f", "f32le", "-",
    ])
    res = subprocess.run(cmd, capture_output=True, timeout=20)
    if res.returncode != 0 or len(res.stdout) < 400:
        return None
    arr = np.frombuffer(res.stdout, dtype=np.float32)
    # 25ms RMS-like envelope at 500 Hz -> smooth and keyframe-invariant
    env = np.abs(arr)
    win = max(1, rate // 40)
    kernel = np.ones(win, dtype=np.float32) / float(win)
    return np.convolve(env, kernel, mode="same")


def sync_section_offset(
    section_path: str,
    reference_audio_path: Optional[str],
    expected_start: float,
    *,
    search_before: float = 12.0,
    search_after: float = 8.0,
) -> float:
    """Recover exact source timestamp of section_path t=0 against full reference audio via FFT correlation."""
    fallback = max(0.0, float(expected_start))
    if not reference_audio_path or not os.path.isfile(reference_audio_path) or not os.path.isfile(section_path):
        return fallback

    try:
        import numpy as np  # type: ignore

        rate = 500
        probe_len = 12.0
        sec_env = _read_pcm_envelope(section_path, 0.0, probe_len, rate=rate)
        if sec_env is None or len(sec_env) < rate * 2 or float(np.std(sec_env)) < 1e-4:
            return fallback

        win_start = max(0.0, expected_start - search_before)
        win_dur = (expected_start + probe_len + search_after) - win_start
        ref_env = _read_pcm_envelope(reference_audio_path, win_start, win_dur, rate=rate)
        if ref_env is None or len(ref_env) <= len(sec_env):
            return fallback

        a = sec_env - float(np.mean(sec_env))
        a_norm = float(np.linalg.norm(a))
        if a_norm < 1e-6:
            return fallback

        b = ref_env - float(np.mean(ref_env))
        n_fft = 1 << (len(a) + len(b) - 1).bit_length()
        corr = np.fft.irfft(np.fft.rfft(b, n_fft) * np.conj(np.fft.rfft(a, n_fft)), n_fft)
        valid = corr[: len(b) - len(a) + 1]

        # Normalize against sliding window energy so loud regions do not bias the match
        b_sq = b * b
        csum = np.concatenate(([0.0], np.cumsum(b_sq, dtype=np.float64)))
        win_energy = np.maximum(1e-8, csum[len(a) :] - csum[: len(b) - len(a) + 1])
        scores = valid / (a_norm * np.sqrt(win_energy))
        best_idx = int(np.argmax(scores))
        best_score = float(scores[best_idx])
        if best_score < 0.45:
            return fallback
        aligned = round(win_start + best_idx / float(rate), 3)
        return max(0.0, aligned)
    except Exception as exc:
        print(f"[download/section] offset sync notice: {exc}", flush=True)
        return fallback


def download_clip_sections(
    video_url: str,
    segments: List[Tuple[float, float]],
    fmt: str = "1080",
    out_dir: Optional[str] = None,
    duration: float = 0.0,
    reference_audio_path: Optional[str] = None,
    padding: float = 6.0,
    progress_hook: Optional[Callable] = None,
    cancel_event: Optional[threading.Event] = None,
    on_section_progress: Optional[Callable[[int, int], None]] = None,
) -> List[Dict]:
    """Losslessly download only the needed clip time spans at full requested resolution."""
    yt_dlp = _import_ytdlp()
    from yt_dlp.utils import download_range_func  # type: ignore

    out_dir = out_dir or local_output_dir()
    if "=" in str(out_dir) or not str(out_dir).strip():
        out_dir = "output"
    os.makedirs(out_dir, exist_ok=True)

    merged = merge_clip_ranges(segments, duration=duration, padding=padding)
    if not merged:
        return []

    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("CANCELLED_BY_USER")

    vid = source_cache_id(video_url) or "video"
    total_sections = len(merged)
    is_http_url = str(video_url or "").strip().lower().startswith(("http://", "https://"))
    if is_http_url and is_socks_proxy():
        # ffmpeg cuts the sections and has no SOCKS support, so it would bypass the proxy.
        # The caller falls back to downloading the whole video.
        raise RuntimeError("section downloads do not work through a SOCKS proxy")

    base_opts: Dict = {
        "format": _format_for(fmt),
        "format_sort": CLIPPER_FORMAT_SORT,
        "quiet": True,
        "noprogress": False,
        "noplaylist": True,
        "playlist_items": "1",
        "match_filter": reject_active_livestream_filter,
        **YTDLP_DOWNLOAD_TUNING,
    }
    _apply_clip_cookie_opt(base_opts)

    # Extract manifest + deciphered stream URLs ONCE instead of repeating webpage + JS challenge per section.
    raw_info: Optional[Dict] = None

    def _extract_meta(cur_opts: Dict) -> Optional[Dict]:
        with create_youtube_dl(cur_opts, ytdlp_mod=yt_dlp) as ydl_meta:
            extracted = _normalize_playlist_info(ydl_meta.extract_info(video_url, download=False))
            if isinstance(extracted, dict) and (extracted.get("formats") or extracted.get("url")):
                if not _LAST_DOWNLOAD_INFO:
                    _populate_download_info(extracted)
                copied = copy.deepcopy(extracted)
                copied.pop("requested_formats", None)
                copied.pop("requested_downloads", None)
                return copied
        return None

    try:
        raw_info = run_ydl_with_cookie_fallback(base_opts, _extract_meta)
    except Exception as meta_err:
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("CANCELLED_BY_USER") from meta_err
        print(f"[download/section] shared extract notice ({meta_err}), will extract per section", flush=True)
        raw_info = None

    if on_section_progress:
        on_section_progress(0, total_sections)

    def _resolve_section_file(stem_path: str) -> Optional[str]:
        for ext in (".mkv", ".mp4", ".webm"):
            cand = f"{stem_path}{ext}"
            if os.path.exists(cand) and os.path.getsize(cand) > 0:
                return cand
        return None

    def _probe_section_has_video(path: str) -> bool:
        """Return True when section file contains a valid non-empty video stream."""
        if not path or not os.path.isfile(path):
            return False
        try:
            pr = subprocess.run(
                [
                    "ffprobe", "-v", "error", "-select_streams", "v:0",
                    "-show_entries", "stream=codec_type,width,height",
                    "-of", "json", path,
                ],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, check=False,
            )
        except FileNotFoundError:
            return True
        except Exception:
            return False
        if pr.returncode != 0:
            return False
        try:
            meta = json.loads(pr.stdout or "{}")
            for st in (meta.get("streams") or []):
                if st.get("codec_type") == "video":
                    w = int(st.get("width") or 0)
                    h = int(st.get("height") or 0)
                    if w > 0 and h > 0:
                        return True
        except Exception:
            return False
        return False

    def _probe_section_timing(path: str, req_s: float, req_e: float) -> Tuple[float, float, float]:
        """Return (seek_origin, cover_start, cover_end) using container PTS when -copyts preserved it."""
        fmt_start = 0.0
        fmt_dur = 0.0
        v_start: Optional[float] = None
        try:
            pr = subprocess.run(
                [
                    "ffprobe", "-v", "error",
                    "-show_entries", "format=start_time,duration:stream=codec_type,start_time",
                    "-of", "json", path,
                ],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, check=True,
            )
            meta = json.loads(pr.stdout or "{}")
            fmt_m = meta.get("format") or {}
            if fmt_m.get("start_time") not in (None, "N/A"):
                fmt_start = float(fmt_m["start_time"])
            if fmt_m.get("duration") not in (None, "N/A"):
                fmt_dur = float(fmt_m["duration"])
            for st in (meta.get("streams") or []):
                if st.get("codec_type") == "video" and st.get("start_time") not in (None, "N/A"):
                    v_start = float(st["start_time"])
                    break
        except Exception:
            pass

        # When -copyts kept real YouTube PTS inside MKV, ffprobe reports format.start_time ~= req_s
        # and format.duration ~= end_pts (not relative length). Seeking with `-ss (target - fmt_start)`
        # hits `target` accurately to <20ms without needing a separate full audio track!
        if fmt_start > 1.0 and abs(fmt_start - req_s) <= 30.0:
            origin = fmt_start
            cover_start = max(fmt_start, v_start) if (v_start is not None and abs(v_start - req_s) <= 30.0) else fmt_start
            cover_end = fmt_dur if fmt_dur > cover_start + 0.5 else (req_s + max(0.5, req_e - req_s))
            return origin, cover_start, cover_end

        origin = sync_section_offset(path, reference_audio_path, req_s)
        actual_dur = fmt_dur if fmt_dur > 0.5 else float(req_e - req_s)
        return origin, origin, origin + actual_dur

    def _download_one(idx: int, rs: float, re_ts: float) -> Dict:
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("CANCELLED_BY_USER")
        sec_stem = os.path.join(out_dir, f"section_{vid}_{fmt}p_{idx:02d}")

        def _cleanup_section_files() -> None:
            for ext in (".mkv", ".mp4", ".webm"):
                old_p = f"{sec_stem}{ext}"
                if os.path.exists(old_p):
                    try:
                        os.remove(old_p)
                    except OSError:
                        pass

        _cleanup_section_files()

        escaped_stem = sec_stem.replace("%", "%%")
        ydl_opts = {
            **base_opts,
            "outtmpl": f"{escaped_stem}.%(ext)s",
            "merge_output_format": "mkv",
            "download_ranges": download_range_func(None, [(rs, re_ts)]),
            "force_keyframes_at_cuts": False,
        }
        if is_http_url:
            ydl_opts["external_downloader_args"] = {
                "ffmpeg_i": _section_ffmpeg_input_args(),
                "ffmpeg_o": ["-copyts"],
            }
        if progress_hook and on_section_progress is None:
            ydl_opts["progress_hooks"] = [progress_hook]

        print(f"[download/section] {idx}/{total_sections}: {rs:.1f}s - {re_ts:.1f}s @ {fmt}p", flush=True)
        sec_path: Optional[str] = None
        if raw_info is not None:
            try:
                with create_youtube_dl(ydl_opts, ytdlp_mod=yt_dlp) as ydl:
                    if hasattr(ydl, "process_video_result"):
                        ydl.process_video_result(copy.deepcopy(raw_info), download=True)
                        sec_path = _resolve_section_file(sec_stem)
                        if sec_path and not _probe_section_has_video(sec_path):
                            print(
                                f"[download/section] section {idx} shared-url produced video-less file, retrying fresh extract",
                                flush=True,
                            )
                            _cleanup_section_files()
                            sec_path = None
            except Exception as reuse_err:
                if cancel_event is not None and cancel_event.is_set():
                    raise RuntimeError("CANCELLED_BY_USER") from reuse_err
                print(f"[download/section] section {idx} shared-url retry via fresh extract: {reuse_err}", flush=True)
                sec_path = None

        if not sec_path:
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("CANCELLED_BY_USER")
            _cleanup_section_files()

            def _extract_section(cur_opts: Dict) -> None:
                with create_youtube_dl(cur_opts, ytdlp_mod=yt_dlp) as ydl:
                    info = _normalize_playlist_info(ydl.extract_info(video_url, download=True))
                    if not get_last_download_info():
                        _populate_download_info(info)

            run_ydl_with_cookie_fallback(ydl_opts, _extract_section)
            sec_path = _resolve_section_file(sec_stem)
            if sec_path and not _probe_section_has_video(sec_path) and "external_downloader_args" in ydl_opts:
                print(
                    f"[download/section] section {idx} produced video-less file, retrying without -copyts",
                    flush=True,
                )
                _cleanup_section_files()
                fallback_opts = {k: v for k, v in ydl_opts.items() if k != "external_downloader_args"}
                run_ydl_with_cookie_fallback(fallback_opts, _extract_section)
                sec_path = _resolve_section_file(sec_stem)

        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("CANCELLED_BY_USER")

        if not sec_path:
            raise RuntimeError(f"Section download {idx} produced an empty file")
        if not _probe_section_has_video(sec_path):
            _cleanup_section_files()
            raise RuntimeError(f"Section download {idx} produced no video stream")

        origin, cover_start, cover_end = _probe_section_timing(sec_path, rs, re_ts)
        return {
            "path": sec_path,
            "start": round(origin, 3),
            "cover_start": round(cover_start, 3),
            "end": round(cover_end, 3),
            "requested_start": rs,
            "requested_end": re_ts,
        }

    workers = min(SECTION_DOWNLOAD_WORKERS, total_sections)
    results_by_idx: Dict[int, Dict] = {}
    if workers <= 1:
        for idx, (rs, re_ts) in enumerate(merged, start=1):
            results_by_idx[idx] = _download_one(idx, rs, re_ts)
            if on_section_progress:
                on_section_progress(len(results_by_idx), total_sections)
    else:
        executor = ThreadPoolExecutor(max_workers=workers)
        try:
            future_to_idx = {
                executor.submit(_download_one, idx, rs, re_ts): idx
                for idx, (rs, re_ts) in enumerate(merged, start=1)
            }
            pending = set(future_to_idx.keys())
            while pending:
                if cancel_event is not None and cancel_event.is_set():
                    for pf in pending:
                        pf.cancel()
                    executor.shutdown(wait=False, cancel_futures=True)
                    raise RuntimeError("CANCELLED_BY_USER")
                done_set, pending = wait(pending, timeout=0.4, return_when=FIRST_COMPLETED)
                for fut in done_set:
                    idx = future_to_idx[fut]
                    try:
                        results_by_idx[idx] = fut.result()
                    except Exception:
                        for pf in pending:
                            pf.cancel()
                        executor.shutdown(wait=False, cancel_futures=True)
                        raise
                    if on_section_progress:
                        on_section_progress(len(results_by_idx), total_sections)
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    return [results_by_idx[idx] for idx in range(1, total_sections + 1)]
