# Copyright (C) 2026 Miqdad
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# This file is part of Luna. See LICENSE and NOTICE at the repository root.

"""Fetch the chat replay of a finished livestream (YouTube or Kick).

Both fetchers are best effort: a stream without a replay, a network error or a
changed API returns an empty list and the clipper carries on without chat.
"""
from __future__ import annotations

import concurrent.futures
import glob
import json
import os
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional

from .config import requests_proxies
from .downloader import _apply_clip_cookie_opt, _import_ytdlp, source_cache_id
from .fast_http import create_youtube_dl
from .signals import ChatMessage, load_youtube_live_chat, parse_kick_messages

KICK_CHAT_URL = "https://kick.com/api/v2/channels/{channel_id}/messages"
# Kick serves chat history in short slices around ``start_time``; sampling a slice
# every few seconds is enough to see the rate change, and caps the request count.
KICK_MAX_REQUESTS = 1500
KICK_MIN_STEP_S = 5.0
KICK_WORKERS = 6
# Longest a job waits for the chat replay once its transcript is ready. YouTube serves about an
# hour of chat in 90 seconds, so cap the wait at 3 minutes to avoid stalling long VODs.
CHAT_WAIT_S = 180.0


def fetch_youtube_live_chat(
    video_url: str,
    out_dir: str,
    video_id: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
) -> List[ChatMessage]:
    """Download the ``live_chat`` replay of a finished YouTube stream through yt-dlp."""
    os.makedirs(out_dir, exist_ok=True)
    if video_id:
        cached = os.path.join(out_dir, f"chat_{video_id}.live_chat.json")
        if os.path.isfile(cached) and os.path.getsize(cached) > 0:
            return load_youtube_live_chat(cached)

    yt_dlp = _import_ytdlp()
    ydl_opts: Dict = {
        "skip_download": True,
        "writesubtitles": True,
        "subtitleslangs": ["live_chat"],
        "outtmpl": os.path.join(out_dir, "chat_%(id)s.%(ext)s"),
        "quiet": True,
        "noprogress": True,
        "noplaylist": True,
        "playlist_items": "1",
    }
    _apply_clip_cookie_opt(ydl_opts)
    if cancel_event is not None:
        def _hook(_d):
            if cancel_event.is_set():
                raise RuntimeError("CANCELLED_BY_USER")
        ydl_opts["progress_hooks"] = [_hook]
    try:
        with create_youtube_dl(ydl_opts, ytdlp_mod=yt_dlp) as ydl:
            info = ydl.extract_info(video_url, download=True) or {}
    except Exception as exc:
        if str(exc) == "CANCELLED_BY_USER":
            raise
        print(f"[chat/youtube] no chat replay: {exc}", flush=True)
        return []
    vid = str(info.get("id") or video_id or "")
    pattern = os.path.join(out_dir, f"chat_{glob.escape(vid)}*.live_chat.json") if vid else os.path.join(out_dir, "chat_*.live_chat.json")
    files = sorted(glob.glob(pattern), key=os.path.getmtime, reverse=True)
    if not files:
        return []
    messages = load_youtube_live_chat(files[0])
    print(f"[chat/youtube] {len(messages)} chat messages from replay", flush=True)
    return messages


def _kick_session():
    proxies = requests_proxies()
    try:
        from curl_cffi import requests as cf_requests  # type: ignore

        # Kick sits behind Cloudflare, which rejects plain Python TLS fingerprints.
        return cf_requests.Session(impersonate="chrome", proxies=proxies, timeout=15)
    except Exception:
        import requests

        sess = requests.Session()
        if proxies:
            sess.proxies.update(proxies)
        sess.headers.update({"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        return sess


def fetch_kick_chat(
    channel_id: str,
    vod_start_ts: float,
    duration: float,
    *,
    cancel_check: Optional[Callable[[], bool]] = None,
    time_budget_s: float = 240.0,
    session=None,
) -> List[ChatMessage]:
    """Sample Kick's chat history across a VOD's time range."""
    if not channel_id or not vod_start_ts or duration <= 0:
        return []
    step = max(KICK_MIN_STEP_S, float(duration) / KICK_MAX_REQUESTS)
    offsets = [i * step for i in range(int(duration // step) + 1)]
    sess = session
    if sess is None:
        sess = _kick_session()
    url = KICK_CHAT_URL.format(channel_id=channel_id)
    started = time.monotonic()
    failures = {"count": 0, "ok": 0}
    lock = threading.Lock()

    def _one(offset: float) -> Optional[Dict]:
        if cancel_check and cancel_check():
            return None
        if time.monotonic() - started > time_budget_s:
            return None
        with lock:
            # A blocked network or a changed API fails every call; stop early instead of 1500 times.
            if failures["ok"] == 0 and failures["count"] >= 6:
                return None
        stamp = datetime.fromtimestamp(vod_start_ts + offset, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        try:
            resp = sess.get(url, params={"start_time": stamp})
            if getattr(resp, "status_code", 0) != 200:
                raise RuntimeError(f"HTTP {getattr(resp, 'status_code', '?')}")
            payload = resp.json()
            with lock:
                failures["ok"] += 1
            return payload
        except Exception:
            with lock:
                failures["count"] += 1
            return None

    pages: List[Dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=KICK_WORKERS) as pool:
        for page in pool.map(_one, offsets):
            if page:
                pages.append(page)
    if not pages:
        print(f"[chat/kick] no chat history ({failures['count']} failed requests)", flush=True)
        return []
    messages = parse_kick_messages(pages, vod_start_ts)
    print(f"[chat/kick] {len(messages)} chat messages from {len(pages)} history slices", flush=True)
    return messages


def _load_chat_cache(path: str) -> Optional[List[ChatMessage]]:
    """Kick chat history saved by an earlier job on the same VOD, or None."""
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return [ChatMessage(**row) for row in json.load(fh)]
    except (OSError, ValueError, TypeError):
        return None


def _save_chat_cache(path: str, messages: List[ChatMessage]) -> None:
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump([vars(m) for m in messages], fh, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError as exc:
        print(f"[chat/kick] could not cache chat replay: {exc}", flush=True)


class _CombinedStopEvent:
    """Stop signal set when the job is cancelled or waiting for chat times out."""

    def __init__(self, stop_event: threading.Event, cancel_event: Optional[threading.Event] = None):
        self._stop_event = stop_event
        self._cancel_event = cancel_event

    def is_set(self) -> bool:
        return self._stop_event.is_set() or (
            self._cancel_event is not None and self._cancel_event.is_set()
        )


class ChatFetch:
    """Fetch the chat replay in the background while the transcript is being made."""

    def __init__(self, url: str, info: Dict, is_kick: bool, out_dir: str, cancel_event: Optional[threading.Event] = None):
        self.messages: List[ChatMessage] = []
        self._cancel_event = cancel_event
        self._stop_event = threading.Event()
        self._stop_signal = _CombinedStopEvent(self._stop_event, cancel_event)
        self._thread = threading.Thread(target=self._run, args=(url, dict(info or {}), is_kick, out_dir), daemon=True)
        self._thread.start()

    def _run(self, url: str, info: Dict, is_kick: bool, out_dir: str) -> None:
        try:
            if not is_kick:
                self.messages = fetch_youtube_live_chat(url, out_dir, video_id=info.get("id"), cancel_event=self._stop_signal)
                return
            cache_id = source_cache_id(url)
            cache_path = os.path.join(out_dir, f"chat_{cache_id}.kick_chat.json") if cache_id else ""
            cached = _load_chat_cache(cache_path)
            if cached is not None:
                self.messages = cached
                return
            messages = fetch_kick_chat(
                str(info.get("channel_id") or ""),
                float(info.get("timestamp") or 0.0),
                float(info.get("duration") or 0.0),
                cancel_check=self._stop_signal.is_set,
            )
            if messages and cache_path and not self._stop_signal.is_set():
                _save_chat_cache(cache_path, messages)
            self.messages = messages
        except Exception as exc:
            print(f"[chat] chat replay skipped: {exc}", flush=True)

    def result(self, timeout: float = CHAT_WAIT_S) -> List[ChatMessage]:
        """The messages, or [] when the replay is still loading after ``timeout`` or the job was cancelled."""
        deadline = time.monotonic() + timeout
        while self._thread.is_alive() and time.monotonic() < deadline:
            if self._cancel_event is not None and self._cancel_event.is_set():
                self._stop_event.set()
                return []
            self._thread.join(0.25)
        if self._thread.is_alive():
            self._stop_event.set()
            print("[chat] chat replay is still loading, continuing without it", flush=True)
            return []
        return self.messages
