# Copyright (C) 2026 Miqdad
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# This file is part of Luna. See LICENSE and NOTICE at the repository root.

"""Clip quality evaluation: run a fixed set of videos, then score human grades.

    python -m luna.eval_clips run --videos eval/videos.json --out eval/runs/<label>
    python -m luna.eval_clips report eval/runs/<label> [--minimum eval/minimum.json]

`run` writes results.json and a grades.csv with empty grade columns. A person fills
those in with y or n, and `report` turns them into pass rates.
"""
import argparse
from contextlib import contextmanager
import csv
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
from typing import Callable, Dict, List, Optional, Sequence, Tuple

CRITERIA = ("complete_thought", "stands_alone", "caption_true", "would_post")
GRADE_COLUMNS = ("video", "clip", "start", "end", "score", "title", "caption", *CRITERIA, "notes")


def _config() -> Dict:
    from .clipper.config import gemini_model, llm_provider, openai_model, transcribe_provider

    provider = llm_provider()
    return {
        "llm_provider": provider,
        "model": openai_model() if provider == "openai" else gemini_model(),
        "transcribe_provider": transcribe_provider(),
    }


def run(videos_path: str, out_dir: str, num_clips: int = 5, quality: str = "720") -> Dict:
    from .clipper import generate_shorts

    with open(videos_path, encoding="utf-8") as f:
        videos = json.load(f)
    os.makedirs(out_dir, exist_ok=True)
    results = {"config": {**_config(), "num_clips": num_clips, "quality": quality}, "videos": []}
    rows: List[Dict] = []
    for video in videos:
        started = time.time()
        entry = {**video, "clips": [], "error": None}
        try:
            out = generate_shorts(video["url"], num_clips=num_clips, download_format=quality,
                                  out_dir=os.path.join(out_dir, video["id"]))
            entry["transcribe_provider"] = out.get("transcribe_provider")
            for i, clip in enumerate(out.get("shorts", []), 1):
                entry["clips"].append({k: clip.get(k) for k in ("title", "start_time", "end_time", "score", "caption", "clip_url", "error")})
                rows.append({
                    "video": video["id"], "clip": i, "start": clip.get("start_time"), "end": clip.get("end_time"),
                    "score": clip.get("score"), "title": clip.get("title"), "caption": clip.get("caption"),
                })
        except Exception as e:  # one bad video must not end the whole run
            entry["error"] = str(e)
        entry["seconds"] = round(time.time() - started, 1)
        results["videos"].append(entry)
        print(f"[eval] {video['id']}: {len(entry['clips'])} clips in {entry['seconds']}s {entry['error'] or ''}", flush=True)

    with open(os.path.join(out_dir, "results.json"), "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)
    with open(os.path.join(out_dir, "grades.csv"), "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=GRADE_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    return results


def _yes(value: str) -> Optional[bool]:
    value = (value or "").strip().lower()
    if value in ("y", "yes", "1", "true"):
        return True
    if value in ("n", "no", "0", "false"):
        return False
    return None


def report(run_dir: str) -> Dict:
    with open(os.path.join(run_dir, "grades.csv"), encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    summary: Dict = {"clips": len(rows), "graded": 0, "pass_rate": {}}
    for name in CRITERIA:
        marks = [_yes(r.get(name, "")) for r in rows]
        marks = [m for m in marks if m is not None]
        summary["pass_rate"][name] = round(sum(marks) / len(marks), 3) if marks else None
    graded = [r for r in rows if _yes(r.get("would_post", "")) is not None]
    summary["graded"] = len(graded)

    def mean_score(post: bool) -> Optional[float]:
        scores = [float(r["score"]) for r in graded if _yes(r["would_post"]) is post and r.get("score")]
        return round(sum(scores) / len(scores), 1) if scores else None

    # If clips people would post do not score higher, the score is not telling users anything.
    summary["mean_score_would_post"] = mean_score(True)
    summary["mean_score_would_not_post"] = mean_score(False)
    return summary


def below_minimum(summary: Dict, minimum: Dict) -> List[str]:
    failures = []
    for name, floor in minimum.get("pass_rate", {}).items():
        rate = summary["pass_rate"].get(name)
        if rate is None or rate < floor:
            failures.append(f"{name}: {rate} < {floor}")
    gap = minimum.get("score_gap")
    if gap is not None:
        good, bad = summary["mean_score_would_post"], summary["mean_score_would_not_post"]
        if good is None or bad is None or good - bad < gap:
            failures.append(f"score gap between posted and not posted clips is under {gap}")
    return failures


_GEMINI_RECALL_STAGES = (
    "final",
    "stage2_selected",
    "stage2_pool",
    "after_drop_overlaps",
    "after_flag_filter",
    "stage1_raw",
)
_RECALL_MIN_OVERLAP_RATIO = 0.5


def _sanitize_cache_id(raw_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(raw_id or "").strip()).strip("._-")
    return cleaned or "video"


def _find_cached_audio_file(vid_dir: str, video_id: Optional[str]) -> Optional[str]:
    if not video_id or not os.path.isdir(vid_dir):
        return None
    for ext in (".m4a", ".webm", ".opus", ".ogg", ".mp3", ".mp4"):
        cand = os.path.join(vid_dir, f"source_{video_id}_audio{ext}")
        if os.path.isfile(cand) and os.path.getsize(cand) > 0:
            return cand
    return None


@contextmanager
def _pinned_gemini_model_ctx(enabled: bool):
    if not enabled:
        yield
        return
    from .clipper import llm as llm_mod

    orig_fallbacks = llm_mod.GEMINI_FALLBACK_MODELS
    orig_discover = llm_mod._discover_gemini_flash_models
    try:
        llm_mod.GEMINI_FALLBACK_MODELS = ()
        llm_mod._discover_gemini_flash_models = lambda *a, **k: []
        yield
    finally:
        llm_mod.GEMINI_FALLBACK_MODELS = orig_fallbacks
        llm_mod._discover_gemini_flash_models = orig_discover


def _gemini_timeout_ms_for_prompt(prompt_len: int) -> int:
    from .clipper.llm import gemini_timeout_ms_for_prompt

    return gemini_timeout_ms_for_prompt("x" * max(0, int(prompt_len)))


class _EvalLLMHarness:
    """Thread-safe Gemini harness adding RPM spacing, record/replay disk cache, and call metadata."""

    def __init__(
        self,
        *,
        llm_cache: str = "record",
        cache_dir: str = os.path.join("eval", "cache", "llm"),
        min_interval: float = 12.0,
        call_fn: Optional[Callable[[str], object]] = None,
    ):
        from .clipper.config import gemini_model

        self.llm_cache = llm_cache
        self.cache_dir = cache_dir
        self.min_interval = max(0.0, float(min_interval))
        self.call_fn = call_fn
        self.model_name = gemini_model()
        self.live_calls = 0
        self.cache_hits = 0
        self.models_seen: List[str] = []
        self._lock = threading.Lock()
        self._last_live_at: Optional[float] = None
        self._tls = threading.local()

    def get_last_call_meta(self) -> Dict:
        return dict(getattr(self._tls, "last_meta", None) or {})

    def _cache_path(self, prompt: str) -> str:
        digest = hashlib.sha256(f"{self.model_name}\n{prompt}".encode("utf-8")).hexdigest()
        return os.path.join(self.cache_dir, f"{digest}.json")

    def _invoke_live_gemini(self, prompt: str) -> Tuple[str, Dict]:
        from .clipper.config import require_gemini_key
        from .clipper.llm import (
            GeminiFallbackExhaustedError,
            _RETRY_DELAY_SECS_RE,
            _is_daily_quota_exhausted_error,
            build_gemini_client,
            build_gemini_json_config,
            gemini_generate_with_fallback,
            gemini_timeout_ms_for_prompt,
        )

        client = build_gemini_client(
            require_gemini_key(),
            timeout_ms=gemini_timeout_ms_for_prompt(prompt),
        )
        cfg = build_gemini_json_config()
        max_rpm_retries = 3
        for attempt in range(max_rpm_retries + 1):
            try:
                resp = gemini_generate_with_fallback(
                    client,
                    contents=prompt,
                    config=cfg,
                    log_prefix="[eval/gemini]",
                )
                model_used = getattr(resp, "model_version", None) or self.model_name
                finish_reason = None
                cands = getattr(resp, "candidates", None) or []
                if cands:
                    fr = getattr(cands[0], "finish_reason", None)
                    finish_reason = getattr(fr, "name", None) or (str(fr) if fr is not None else None)
                usage = getattr(resp, "usage_metadata", None)
                output_tokens = getattr(usage, "candidates_token_count", None) if usage is not None else None
                thoughts_tokens = getattr(usage, "thoughts_token_count", None) if usage is not None else None
                return (getattr(resp, "text", None) or ""), {
                    "model_used": model_used,
                    "finish_reason": finish_reason,
                    "output_tokens": output_tokens,
                    "thoughts_tokens": thoughts_tokens,
                }
            except GeminiFallbackExhaustedError as exc:
                err_str = str(exc)
                low = err_str.lower()
                is_rpm_429 = ("429" in low or "resource_exhausted" in low) and not _is_daily_quota_exhausted_error(
                    err_str
                )
                if not is_rpm_429 or attempt >= max_rpm_retries:
                    raise
                m = _RETRY_DELAY_SECS_RE.search(err_str)
                wait_s = min(65.0, max(self.min_interval, float(int(m.group(1)) + 2) if m else 15.0 * (attempt + 1)))
                print(f"[eval/gemini] 429 RPM limit; sleeping {wait_s:.1f}s (retry {attempt + 1}/{max_rpm_retries})...", flush=True)
                time.sleep(wait_s)
        raise RuntimeError("Unreachable Gemini retry exit")

    def __call__(self, prompt: str) -> str:
        cache_path = self._cache_path(prompt)
        with self._lock:
            if self.llm_cache in ("record", "replay") and os.path.isfile(cache_path):
                with open(cache_path, encoding="utf-8") as f:
                    cached = json.load(f)
                cached_fr = str(cached.get("finish_reason") or "").upper()
                if not (self.llm_cache == "record" and cached_fr == "MAX_TOKENS"):
                    self.cache_hits += 1
                    meta = {
                        "model_used": cached.get("model_used") or self.model_name,
                        "finish_reason": cached.get("finish_reason"),
                        "output_tokens": cached.get("output_tokens"),
                        "thoughts_tokens": cached.get("thoughts_tokens"),
                    }
                    self._tls.last_meta = meta
                    if meta["model_used"] and meta["model_used"] not in self.models_seen:
                        self.models_seen.append(meta["model_used"])
                    return str(cached.get("text") or "")
            if self.llm_cache == "replay":
                key_short = os.path.basename(cache_path)[:12]
                raise RuntimeError(
                    f"LLM replay cache miss for key={key_short} (model={self.model_name}). "
                    "Re-run with --llm-cache record to populate eval/cache/llm/."
                )

            if self._last_live_at is not None and self.min_interval > 0.0:
                elapsed = time.monotonic() - self._last_live_at
                if elapsed < self.min_interval:
                    time.sleep(self.min_interval - elapsed)

            self._tls.last_meta = {}
            if self.call_fn is not None:
                raw_res = self.call_fn(prompt)
                if isinstance(raw_res, dict):
                    text = str(raw_res.get("text") or "")
                    meta = {
                        "model_used": raw_res.get("model_used") or self.model_name,
                        "finish_reason": raw_res.get("finish_reason") or "STOP",
                        "output_tokens": raw_res.get("output_tokens"),
                        "thoughts_tokens": raw_res.get("thoughts_tokens"),
                    }
                else:
                    text = str(raw_res or "")
                    meta = {"model_used": self.model_name, "finish_reason": "STOP"}
            else:
                text, meta = self._invoke_live_gemini(prompt)

            self._last_live_at = time.monotonic()
            self.live_calls += 1
            self._tls.last_meta = meta
            if meta.get("model_used") and meta["model_used"] not in self.models_seen:
                self.models_seen.append(meta["model_used"])

            if self.llm_cache == "record" and str(meta.get("finish_reason") or "").upper() != "MAX_TOKENS":
                os.makedirs(self.cache_dir, exist_ok=True)
                with open(cache_path, "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "model": self.model_name,
                            "model_used": meta.get("model_used"),
                            "finish_reason": meta.get("finish_reason"),
                            "output_tokens": meta.get("output_tokens"),
                            "thoughts_tokens": meta.get("thoughts_tokens"),
                            "text": text,
                        },
                        f,
                        indent=2,
                        ensure_ascii=False,
                    )
            return text


def _load_or_fetch_video_cache(
    entry: Dict,
    videos_cache_dir: str,
    *,
    mode: str,
    audio_mode: str,
    allow_transcribe: bool = False,
    refetch: bool = False,
) -> Tuple[Dict, Dict, Optional[str]]:
    from .clipper.downloader import (
        _extract_youtube_video_id,
        _resolve_local_path,
        download_audio_only,
        probe_youtube_metadata,
    )
    from .clipper.pipeline import _probe_local_media_duration, should_fetch_audio
    from .clipper.transcriber import fetch_native_transcript_only, transcribe_local

    vid_key = _sanitize_cache_id(entry.get("id") or "")
    vid_dir = os.path.join(videos_cache_dir, vid_key)
    tx_path = os.path.join(vid_dir, "transcript.json")
    meta_path = os.path.join(vid_dir, "meta.json")
    video_src = str(entry.get("video") or "").strip()
    local_path = _resolve_local_path(video_src)
    yt_id = _extract_youtube_video_id(video_src) if not local_path else None

    if refetch or not (os.path.isfile(tx_path) and os.path.isfile(meta_path)):
        os.makedirs(vid_dir, exist_ok=True)
        if local_path:
            dur = _probe_local_media_duration(local_path)
            if not allow_transcribe:
                raise RuntimeError(
                    f"Video '{vid_key}' is a local file without cached transcript. "
                    "Re-run with --allow-transcribe to generate and cache its transcript once."
                )
            transcript = transcribe_local(local_path)
            has_native_subs = False
            meta = {
                "id": vid_key,
                "video": video_src,
                "title": os.path.splitext(os.path.basename(local_path))[0],
                "channel": "",
                "duration": float(dur or transcript.get("duration") or 0.0),
                "heatmap": [],
                "chapters": [],
                "provider": transcript.get("provider") or "Whisper",
                "has_native_subs": has_native_subs,
            }
        else:
            probed = probe_youtube_metadata(video_src) or {}
            transcript = fetch_native_transcript_only(video_src, out_dir=vid_dir)
            has_native_subs = bool(transcript and transcript.get("segments"))
            if not has_native_subs:
                if not allow_transcribe:
                    raise RuntimeError(
                        f"Video '{vid_key}' has no native YouTube captions. "
                        "Re-run with --allow-transcribe to download audio once and transcribe to cache."
                    )
                with tempfile.TemporaryDirectory(prefix=f"luna_eval_tx_{vid_key}_") as tmp_dir:
                    tmp_audio = download_audio_only(video_src, out_dir=tmp_dir)
                    transcript = transcribe_local(tmp_audio, video_url=video_src)
            if not transcript or not transcript.get("segments"):
                raise RuntimeError(f"Could not obtain transcript segments for '{vid_key}'.")
            dur = float(probed.get("duration") or transcript.get("duration") or 0.0)
            provider = transcript.get("provider") or ("YouTube Captions" if has_native_subs else "Whisper")
            meta = {
                "id": probed.get("id") or yt_id or vid_key,
                "video": video_src,
                "title": probed.get("title") or "",
                "channel": probed.get("channel") or probed.get("uploader") or "",
                "duration": dur,
                "heatmap": probed.get("heatmap") or [],
                "chapters": probed.get("chapters") or [],
                "provider": provider,
                "has_native_subs": has_native_subs,
            }
        transcript["provider"] = meta["provider"]
        if not transcript.get("duration") and meta["duration"]:
            transcript["duration"] = meta["duration"]
        with open(tx_path, "w", encoding="utf-8") as f:
            json.dump(transcript, f, ensure_ascii=False)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2, ensure_ascii=False)
    else:
        with open(tx_path, encoding="utf-8") as f:
            transcript = json.load(f)
        with open(meta_path, encoding="utf-8") as f:
            meta = json.load(f)
        if not transcript.get("provider") and meta.get("provider"):
            transcript["provider"] = meta["provider"]

    media_path: Optional[str] = None
    if mode == "local" and audio_mode == "cache":
        want_audio = should_fetch_audio(
            bool(meta.get("has_native_subs")),
            True,
            bool(meta.get("heatmap")),
            float(meta.get("duration") or 0.0),
        )
        if want_audio:
            if local_path:
                media_path = local_path
            else:
                cached_aud = _find_cached_audio_file(vid_dir, yt_id or meta.get("id"))
                if cached_aud and not refetch:
                    media_path = cached_aud
                else:
                    media_path = download_audio_only(
                        video_src,
                        out_dir=vid_dir,
                        low_bitrate=bool(meta.get("has_native_subs")),
                    )

    return transcript, meta, media_path


def _moment_matches_spans(moment: Dict, spans: Sequence[Sequence[object]], min_ratio: float = _RECALL_MIN_OVERLAP_RATIO) -> bool:
    ms = float(moment["start"])
    me = float(moment["end"])
    mdur = me - ms
    if mdur <= 0.0:
        return False
    for item in spans or ():
        if isinstance(item, dict):
            cs, ce = float(item["start_time"]), float(item["end_time"])
        else:
            cs, ce = float(item[0]), float(item[1])
        ov = min(me, ce) - max(ms, cs)
        if ov >= mdur * min_ratio:
            return True
    return False


def _moment_last_stage(moment: Dict, trace: Dict, *, mode: str) -> str:
    if mode == "local":
        if _moment_matches_spans(moment, trace.get("chosen") or ()):
            return "chosen"
        if _moment_matches_spans(moment, trace.get("candidates") or ()):
            return "candidates"
        return "missed_candidates"
    for stage in _GEMINI_RECALL_STAGES:
        if _moment_matches_spans(moment, trace.get(stage) or ()):
            return stage
    ms, me = float(moment["start"]), float(moment["end"])
    for win in trace.get("windows") or ():
        if win.get("status") != "failed":
            continue
        rng = win.get("range") or ()
        if len(rng) == 2 and min(me, float(rng[1])) > max(ms, float(rng[0])):
            return "failed_window"
    return "missed_in_s1"


def _parse_n_multipliers(n_mult_arg: Optional[str], mode: str) -> List[int]:
    raw = n_mult_arg if n_mult_arg is not None else ("1,2" if mode == "local" else "1")
    out: List[int] = []
    for part in str(raw).split(","):
        tok = part.strip()
        if not tok:
            continue
        val = max(1, int(tok))
        if val not in out:
            out.append(val)
    return out or ([1, 2] if mode == "local" else [1])


def _format_recall_markdown(report_data: Dict) -> str:
    mode = report_data["mode"]
    agg = report_data["aggregate"]
    r1 = f"{agg['recall_by_mult'].get('1', 0.0):.3f}" if "1" in agg["recall_by_mult"] else "-"
    r2 = f"{agg['recall_by_mult'].get('2', 0.0):.3f}" if "2" in agg["recall_by_mult"] else "-"
    lines = [
        f"# Recall Eval ({mode})",
        "",
        "| Step | Mode | Recall N | Recall 2N | Killed at | windows_failed | LLM calls |",
        "|---|---|---|---|---|---|---|",
        f"| current | {mode} | {r1} | {r2} | {agg['death_summary']} | {agg['windows_failed']} | {agg['live_calls']} |",
        "",
        "## Per-Video Breakdown",
        "",
    ]
    for vid in report_data["videos"]:
        lines.append(
            f"- **{vid['id']}** (dur={vid['duration']:.0f}s, num_clips={vid['num_clips']}, "
            f"coverage={vid['coverage_pct']}%, audio={vid['audio_signal']}, "
            f"windows_failed={vid['windows_failed']}, models={vid['models_used']})"
        )
        if vid.get("stream_signals"):
            lines.append(f"  - stream signals: {vid['stream_signals']}")
        for mult_k, mres in vid["by_mult"].items():
            lines.append(
                f"  - {mult_k}xN (clips={mres['requested_clips']}): "
                f"caught {mres['caught']}/{mres['total_moments']} ({mres['recall']:.3f})"
            )
        for row in vid["moment_stages"]:
            lines.append(
                f"  - [{row['start']:.1f}-{row['end']:.1f}] `{row['last_stage']}` {row.get('note', '')}".rstrip()
            )
    return "\n".join(lines) + "\n"


def recall(
    truth_path: str,
    *,
    mode: str,
    n_mult: Optional[str] = None,
    only: Optional[Sequence[str]] = None,
    llm_cache: str = "record",
    pin_model: bool = False,
    min_interval: float = 12.0,
    audio_mode: str = "cache",
    allow_transcribe: bool = False,
    refetch: bool = False,
    out_dir: Optional[str] = None,
    cache_root: str = os.path.join("eval", "cache"),
    llm_call_fn: Optional[Callable[[str], object]] = None,
    use_signals: bool = True,
) -> Dict:
    """Measure end-to-end highlight recall against manually curated viral moments."""
    from .clipper.chat_replay import fetch_youtube_live_chat
    from .clipper.highlights import get_highlights
    from .clipper.signals import build_stream_signals

    with open(truth_path, encoding="utf-8") as f:
        truth_items = json.load(f)
    only_set = set(only or ())
    if only_set:
        truth_items = [item for item in truth_items if str(item.get("id") or "") in only_set]
    if not truth_items:
        raise ValueError("No evaluation videos matched in truth file.")

    mults = _parse_n_multipliers(n_mult, mode)
    videos_cache_dir = os.path.join(cache_root, "videos")
    llm_cache_dir = os.path.join(cache_root, "llm")
    zero_api = mode == "local"

    harness = (
        None
        if zero_api
        else _EvalLLMHarness(
            llm_cache=llm_cache,
            cache_dir=llm_cache_dir,
            min_interval=min_interval,
            call_fn=llm_call_fn,
        )
    )

    video_reports: List[Dict] = []
    total_moments = 0
    caught_by_mult: Dict[int, int] = {m: 0 for m in mults}
    death_counts: Dict[str, int] = {}
    total_win_failed = 0

    with _pinned_gemini_model_ctx(bool(pin_model and not zero_api)):
        for entry in truth_items:
            vid_id = str(entry.get("id") or _sanitize_cache_id(entry.get("video") or ""))
            base_n = int(entry.get("num_clips") or 5)
            moments = list(entry.get("moments") or ())
            transcript, meta, media_path = _load_or_fetch_video_cache(
                entry,
                videos_cache_dir,
                mode=mode,
                audio_mode=audio_mode,
                allow_transcribe=allow_transcribe,
                refetch=refetch,
            )

            signals = None
            if use_signals and entry.get("stream"):
                chat = fetch_youtube_live_chat(
                    str(entry["video"]), os.path.join(videos_cache_dir, _sanitize_cache_id(vid_id)), video_id=meta.get("id")
                )
                if not chat:
                    raise RuntimeError(f"No chat replay for stream '{vid_id}', so its signals cannot be measured.")
                signals = build_stream_signals(
                    duration=float(meta.get("duration") or 0.0), segments=transcript["segments"], chat_messages=chat
                )

            by_mult: Dict[str, Dict] = {}
            primary_trace: Dict = {}
            primary_mult = mults[0]
            for mult in mults:
                req_n = max(1, base_n * mult)
                tr: Dict = {}
                res = get_highlights(
                    transcript,
                    num_clips=req_n,
                    llm_fn=harness if harness is not None else None,
                    heatmap=meta.get("heatmap") or None,
                    media_path=media_path,
                    zero_api=zero_api,
                    min_clip_s=20.0,
                    max_clip_s=70.0,
                    polish_boundaries=True,
                    video_title=meta.get("title") or None,
                    video_channel=meta.get("channel") or None,
                    chapters=meta.get("chapters") or None,
                    trace=tr,
                    signals=signals,
                )
                picked = res.get("highlights") or []
                caught = sum(1 for mom in moments if _moment_matches_spans(mom, picked))
                recall_val = round(caught / len(moments), 4) if moments else 0.0
                by_mult[str(mult)] = {
                    "requested_clips": req_n,
                    "caught": caught,
                    "total_moments": len(moments),
                    "recall": recall_val,
                    "trace": tr,
                }
                caught_by_mult[mult] += caught
                if mult == primary_mult:
                    primary_trace = tr

            moment_stages: List[Dict] = []
            for mom in moments:
                stage = _moment_last_stage(mom, primary_trace, mode=mode)
                death_counts[stage] = death_counts.get(stage, 0) + 1
                moment_stages.append({
                    "start": float(mom["start"]),
                    "end": float(mom["end"]),
                    "note": str(mom.get("note") or ""),
                    "last_stage": stage,
                })

            total_moments += len(moments)
            win_failed = int(primary_trace.get("windows_failed") or 0)
            total_win_failed += win_failed
            models_used = sorted(
                {w["model_used"] for w in (primary_trace.get("windows") or ()) if w.get("model_used")}
            )
            video_reports.append({
                "id": vid_id,
                "num_clips": base_n,
                "duration": float(meta.get("duration") or primary_trace.get("duration") or 0.0),
                "transcript_provider": primary_trace.get("transcript_provider") or meta.get("provider"),
                "stream_signals": signals.summary() if signals is not None else None,
                "audio_signal": primary_trace.get("audio_signal", "none"),
                "coverage_pct": primary_trace.get("coverage_pct", 0.0),
                "windows_total": primary_trace.get("windows_total", 0),
                "windows_failed": win_failed,
                "models_used": models_used,
                "by_mult": by_mult,
                "moment_stages": moment_stages,
            })

    mean_by_mult = {
        str(m): round(caught_by_mult[m] / total_moments, 4) if total_moments else 0.0
        for m in mults
    }
    death_summary = ", ".join(f"{k}:{v}" for k, v in sorted(death_counts.items()))
    report_data = {
        "mode": mode,
        "truth_path": truth_path,
        "pin_model": bool(pin_model),
        "audio_mode": audio_mode,
        "videos": video_reports,
        "aggregate": {
            "total_moments": total_moments,
            "caught_by_mult": {str(k): v for k, v in caught_by_mult.items()},
            "recall_by_mult": mean_by_mult,
            "death_counts": death_counts,
            "death_summary": death_summary or "none",
            "windows_failed": total_win_failed,
            "live_calls": harness.live_calls if harness is not None else 0,
            "cache_hits": harness.cache_hits if harness is not None else 0,
            "models_used": list(harness.models_seen) if harness is not None else [],
        },
    }
    md_text = _format_recall_markdown(report_data)
    print(md_text, flush=True)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        with open(os.path.join(out_dir, "recall_report.json"), "w", encoding="utf-8") as f:
            json.dump(report_data, f, indent=2, ensure_ascii=False)
        with open(os.path.join(out_dir, "recall_report.md"), "w", encoding="utf-8") as f:
            f.write(md_text)
    return report_data


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m luna.eval_clips")
    sub = parser.add_subparsers(dest="command", required=True)
    p_run = sub.add_parser("run", help="run the pipeline on every video in the list")
    p_run.add_argument("--videos", required=True)
    p_run.add_argument("--out", required=True)
    p_run.add_argument("--clips", type=int, default=5)
    p_run.add_argument("--quality", default="720")
    p_report = sub.add_parser("report", help="summarize the grades of a run")
    p_report.add_argument("run_dir")
    p_report.add_argument("--minimum", help="JSON with pass_rate floors and score_gap; exit 1 when not met")
    p_recall = sub.add_parser("recall", help="measure recall against curated ground-truth moments")
    p_recall.add_argument("--truth", required=True)
    p_recall.add_argument("--mode", choices=["local", "gemini"], required=True)
    p_recall.add_argument("--n-mult", default=None)
    p_recall.add_argument("--only", nargs="*", default=None)
    p_recall.add_argument("--llm-cache", choices=["record", "replay", "off"], default="record")
    p_recall.add_argument("--pin-model", action="store_true")
    p_recall.add_argument("--min-interval", type=float, default=12.0)
    p_recall.add_argument("--audio", choices=["none", "cache"], default="cache")
    p_recall.add_argument("--allow-transcribe", action="store_true")
    p_recall.add_argument("--refetch", action="store_true")
    p_recall.add_argument("--no-signals", action="store_true", help="ignore chat replay on entries marked as streams")
    p_recall.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    if args.command == "run":
        run(args.videos, args.out, args.clips, args.quality)
        return 0
    if args.command == "recall":
        recall(
            args.truth,
            mode=args.mode,
            n_mult=args.n_mult,
            only=args.only,
            llm_cache=args.llm_cache,
            pin_model=args.pin_model,
            min_interval=args.min_interval,
            audio_mode=args.audio,
            allow_transcribe=args.allow_transcribe,
            refetch=args.refetch,
            out_dir=args.out,
            use_signals=not args.no_signals,
        )
        return 0
    summary = report(args.run_dir)
    print(json.dumps(summary, indent=2))
    if args.minimum:
        with open(args.minimum, encoding="utf-8") as f:
            failures = below_minimum(summary, json.load(f))
        for line in failures:
            print(f"below minimum: {line}")
        return 1 if failures else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
