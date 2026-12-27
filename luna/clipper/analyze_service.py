# SPDX-License-Identifier: AGPL-3.0-or-later
# This file is part of Luna. See LICENSE and NOTICE at the repository root.
#
# P0/P1 Analyze-Only, pre-render curation, custom range, manual transcript,
# export, and manual merge concepts are adapted from
# galihjuansaputra/cheat-clip-pro (https://github.com/galihjuansaputra/cheat-clip-pro),
# licensed under the MIT License:
#
# MIT License
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Backend for the isolated Analyze-Only, pre-render curation and export mode."""

import copy
import importlib
import json
import math
import os
import re
import shutil
import subprocess
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from . import branding_assets, branding_postprocess
from .caption_parser import parse_transcript
from .clipper import (
    _get_encoder_flags,
    _probe_has_audio,
    _run_ffmpeg,
    crop_highlights_local,
)
from .config import clip_language, free_fast_mode, normalize_clip_language, transcribe_provider
from .downloader import (
    _extract_youtube_video_id,
    download_audio_only,
    download_clip_sections,
    probe_youtube_metadata,
)
from .highlights import get_highlights
from .transcriber import (
    fetch_native_transcript_only,
    speech_to_text_unavailable_reason,
    transcribe_local,
)

ANALYSES_DIRNAME = "_analyses"
TRANSCRIPTS_DIRNAME = "_transcripts"
ANALYSIS_ID_RE = re.compile(r"^[0-9a-f]{8,32}$")
TRANSCRIPT_ID_RE = re.compile(r"^[0-9a-f]{8,32}$")
CLIP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
RAW_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,160}$")
MAX_TRIM_DELTA_S = 120.0
MIN_CLIP_DURATION_S = 1.0
ALLOWED_ASPECT_RATIOS = frozenset({"9:16", "3:4", "1:1", "16:9", "original"})
ALLOWED_FRAMING_MODES = frozenset({"auto", "dual_face", "gaming"})


def normalize_framing_options(
    aspect_ratio: str,
    use_face_detect: Any = False,
    framing_mode: Any = "auto",
) -> Tuple[bool, str]:
    raw_mode = str(framing_mode if framing_mode is not None else "auto").strip().lower() or "auto"
    if raw_mode not in ALLOWED_FRAMING_MODES:
        raise AnalysisValidationError("framing_mode must be 'auto', 'dual_face', or 'gaming'.")
    if not isinstance(use_face_detect, bool):
        raise AnalysisValidationError("use_face_detect must be a boolean.")
    if aspect_ratio in ("16:9", "original"):
        return False, "auto"
    if aspect_ratio in ("3:4", "1:1") and raw_mode in ("dual_face", "gaming"):
        return True, "auto"
    if aspect_ratio == "9:16" and raw_mode in ("dual_face", "gaming"):
        return True, raw_mode
    return use_face_detect, "auto"
ALLOWED_RENDER_MODES = frozenset({"individual", "merged"})
MIN_ANALYSIS_RANGE_S = 15.0
MIN_MERGED_CLIPS = 2
MAX_MERGED_CLIPS = 15
MAX_MERGED_DURATION_S = 1800.0
ALLOWED_EXPORT_FORMATS = frozenset({"timestamps", "markdown", "json", "srt"})
ALLOWED_EXPORT_SCOPES = frozenset({"all", "marked"})
ALLOWED_TS_STYLES = frozenset({"only", "with_title", "youtube_chapters"})


class AnalysisValidationError(ValueError):
    """Invalid analysis input or stored-data field."""


class AnalysisNotFoundError(LookupError):
    """Analysis record does not exist."""


class ClipNotFoundError(LookupError):
    """Clip does not exist inside an analysis."""


_analyze_jobs: Dict[str, Dict[str, Any]] = {}
_analyze_jobs_lock = threading.Lock()
_analyze_cancel_events: Dict[str, threading.Event] = {}
_render_jobs: Dict[str, Dict[str, Any]] = {}
_render_jobs_lock = threading.Lock()


def _app_module():
    return importlib.import_module("luna.app")


def _output_dir() -> str:
    return str(_app_module().OUTPUT_DIR)


def _analyses_root() -> str:
    return os.path.join(_output_dir(), ANALYSES_DIRNAME)


def _is_inside(path: str, root: str) -> bool:
    target = os.path.realpath(os.path.abspath(path))
    base = os.path.realpath(os.path.abspath(root))
    try:
        return os.path.commonpath([base, target]) == base
    except ValueError:
        return False


def normalize_analysis_id(analysis_id: str) -> str:
    value = str(analysis_id or "").strip().lower()
    if not ANALYSIS_ID_RE.fullmatch(value):
        raise AnalysisValidationError("Invalid analysis ID.")
    return value


def normalize_clip_id(clip_id: str) -> str:
    value = str(clip_id or "").strip()
    if not CLIP_ID_RE.fullmatch(value):
        raise AnalysisValidationError("Invalid clip ID.")
    return value


def analysis_file_path(analysis_id: str) -> str:
    aid = normalize_analysis_id(analysis_id)
    path = os.path.join(_analyses_root(), f"{aid}.json")
    if not _is_inside(path, _analyses_root()):
        raise AnalysisValidationError("Invalid analysis path.")
    return path


def analysis_dir_path(analysis_id: str) -> str:
    aid = normalize_analysis_id(analysis_id)
    path = os.path.join(_analyses_root(), aid)
    if not _is_inside(path, _analyses_root()):
        raise AnalysisValidationError("Invalid analysis path.")
    return path


def raw_dir_path(analysis_id: str) -> str:
    path = os.path.join(analysis_dir_path(analysis_id), "raw")
    if not _is_inside(path, _analyses_root()):
        raise AnalysisValidationError("Invalid raw clip path.")
    return path


def _transcripts_root() -> str:
    return os.path.join(_analyses_root(), TRANSCRIPTS_DIRNAME)


def normalize_transcript_id(transcript_id: str) -> str:
    value = str(transcript_id or "").strip().lower()
    if not TRANSCRIPT_ID_RE.fullmatch(value):
        raise AnalysisValidationError("Invalid transcript ID.")
    return value


def transcript_file_path(transcript_id: str) -> str:
    tid = normalize_transcript_id(transcript_id)
    root = _transcripts_root()
    path = os.path.join(root, f"{tid}.json")
    if not _is_inside(path, root):
        raise AnalysisValidationError("Invalid transcript path.")
    return path


def _new_transcript_id() -> str:
    root = _transcripts_root()
    for _ in range(10):
        tid = uuid.uuid4().hex[:12]
        if not os.path.exists(os.path.join(root, f"{tid}.json")):
            return tid
    return uuid.uuid4().hex[:16]


def upload_transcript(filename: str, data: bytes) -> Dict[str, Any]:
    parsed = parse_transcript(data, filename)
    tid = _new_transcript_id()
    record = {
        "transcript_id": tid,
        "filename": parsed["filename"],
        "format": parsed["format"],
        "duration": parsed["duration"],
        "segments": parsed["segments"],
        "created_at": _now_iso(),
    }
    path = transcript_file_path(tid)
    try:
        _atomic_write_json(path, record)
    except Exception:
        if os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass
        raise
    preview = [
        {"start": seg["start"], "end": seg["end"], "text": seg["text"]}
        for seg in parsed["segments"][:3]
    ]
    return {
        "transcript_id": tid,
        "filename": parsed["filename"],
        "format": parsed["format"],
        "segment_count": parsed["segment_count"],
        "duration": parsed["duration"],
        "preview": preview,
    }


def load_staged_transcript(transcript_id: str) -> Dict[str, Any]:
    path = transcript_file_path(transcript_id)
    if not os.path.isfile(path):
        raise AnalysisNotFoundError("Uploaded transcript not found. Please upload it again.")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise AnalysisValidationError("Stored transcript could not be read.") from exc
    if not isinstance(data, dict) or not isinstance(data.get("segments"), list) or not data["segments"]:
        raise AnalysisValidationError("Stored transcript is invalid.")
    return data


def delete_staged_transcript(transcript_id: str) -> None:
    path = transcript_file_path(transcript_id)
    if not os.path.isfile(path):
        raise AnalysisNotFoundError("Uploaded transcript not found.")
    try:
        os.remove(path)
    except OSError as exc:
        raise RuntimeError(f"Could not delete transcript: {exc}") from exc


def _asset_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except branding_assets.AssetValidationError as exc:
        raise AnalysisValidationError(str(exc)) from exc
    except branding_assets.AssetNotFoundError as exc:
        raise AnalysisNotFoundError(str(exc)) from exc


def list_branding_assets() -> Dict[str, Any]:
    return _asset_call(branding_assets.list_assets)


def upload_branding_watermark(filename: str, data: bytes) -> Dict[str, Any]:
    return _asset_call(branding_assets.upload_watermark, filename, data)


def upload_branding_sfx(filename: str, data: bytes) -> Dict[str, Any]:
    return _asset_call(branding_assets.upload_sfx, filename, data)


def get_sfx_storage() -> Dict[str, Any]:
    return _asset_call(branding_assets.get_sfx_storage_info)


def set_sfx_storage(path: str) -> Dict[str, Any]:
    return _asset_call(branding_assets.set_sfx_storage_dir, path)


def import_branding_sfx_url(url: str) -> Dict[str, Any]:
    return _asset_call(branding_assets.import_sfx_from_url, url)


def upload_branding_font(filename: str, data: bytes) -> Dict[str, Any]:
    return _asset_call(branding_assets.upload_font, filename, data)


def delete_branding_asset(kind: str, asset_id: str) -> None:
    _asset_call(branding_assets.delete_asset, kind, asset_id)


def resolve_branding_asset_file(kind: str, asset_id: str) -> Tuple[str, str]:
    return _asset_call(branding_assets.resolve_asset_file, kind, asset_id)


def _parse_range_value(value: Any, field: str) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool):
        raise AnalysisValidationError(f"{field} must be a number of seconds or MM:SS / HH:MM:SS.")
    if isinstance(value, (int, float)):
        num = float(value)
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if ":" in raw:
            parts = [part.strip() for part in raw.split(":")]
            if len(parts) not in (2, 3) or any(not part for part in parts):
                raise AnalysisValidationError(f"{field} must use MM:SS or HH:MM:SS.")
            if any(part.startswith("-") for part in parts):
                raise AnalysisValidationError(f"{field} must not be negative.")
            try:
                if len(parts) == 2:
                    hours = 0
                    minutes = int(parts[0])
                    seconds = float(parts[1])
                else:
                    hours = int(parts[0])
                    minutes = int(parts[1])
                    seconds = float(parts[2])
            except ValueError as exc:
                raise AnalysisValidationError(f"{field} must use MM:SS or HH:MM:SS.") from exc
            if hours < 0 or minutes < 0 or seconds < 0:
                raise AnalysisValidationError(f"{field} must not be negative.")
            if len(parts) == 3 and minutes >= 60:
                raise AnalysisValidationError(f"{field} minutes must be less than 60.")
            if seconds >= 60:
                raise AnalysisValidationError(f"{field} seconds must be less than 60.")
            num = hours * 3600.0 + minutes * 60.0 + seconds
        else:
            try:
                num = float(raw)
            except ValueError as exc:
                raise AnalysisValidationError(f"{field} must be a number of seconds or MM:SS / HH:MM:SS.") from exc
    else:
        raise AnalysisValidationError(f"{field} must be a number of seconds or MM:SS / HH:MM:SS.")
    if not math.isfinite(num):
        raise AnalysisValidationError(f"{field} must be a finite number.")
    return num


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _atomic_write_json(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _read_analysis_file(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise AnalysisValidationError("Stored analysis is invalid.")
    return data


def load_analysis(analysis_id: str) -> Dict[str, Any]:
    path = analysis_file_path(analysis_id)
    if not os.path.isfile(path):
        raise AnalysisNotFoundError("Analysis not found.")
    try:
        data = _read_analysis_file(path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise AnalysisValidationError(f"Could not read analysis: {exc}") from exc
    data.setdefault("analysis_range", None)
    if not data.get("transcript_source"):
        data["transcript_source"] = "youtube" if data.get("source_type") == "youtube" else "whisper"
    return data


def save_analysis(analysis: Dict[str, Any], analysis_id: Optional[str] = None) -> str:
    aid = normalize_analysis_id(str(analysis_id or analysis.get("analysis_id") or ""))
    analysis["analysis_id"] = aid
    _atomic_write_json(analysis_file_path(aid), analysis)
    return aid


def delete_analysis(analysis_id: str) -> None:
    aid = normalize_analysis_id(analysis_id)
    path = analysis_file_path(aid)
    if not os.path.isfile(path):
        raise AnalysisNotFoundError("Analysis not found.")
    try:
        os.remove(path)
    except OSError as exc:
        raise RuntimeError(f"Could not delete analysis: {exc}") from exc
    folder = analysis_dir_path(aid)
    if os.path.isdir(folder) and _is_inside(folder, _analyses_root()):
        shutil.rmtree(folder, ignore_errors=True)


def _normalize_heatmap(raw: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        try:
            start = max(0.0, float(item.get("start", item.get("start_time", 0.0))))
            end = float(item.get("end", item.get("end_time", 0.0)))
            value = float(item.get("value", 0.0))
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(start) and math.isfinite(end) and math.isfinite(value)):
            continue
        if end <= start:
            continue
        out.append({
            "start": round(start, 2),
            "end": round(end, 2),
            "value": round(max(0.0, min(1.0, value)), 3),
        })
    out.sort(key=lambda b: b["start"])
    return out


def _normalize_transcript(transcript: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for seg in (transcript or {}).get("segments") or []:
        if not isinstance(seg, dict):
            continue
        try:
            start = float(seg.get("start", 0.0))
            end = float(seg.get("end", start))
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(start) and math.isfinite(end)):
            continue
        start = max(0.0, start)
        if end < start:
            end = start
        text = " ".join(str(seg.get("text") or "").split()).strip()
        if not text:
            continue
        out.append({
            "index": len(out),
            "start": round(start, 3),
            "end": round(end, 3),
            "text": text,
        })
    return out


def _clip_segments(segments: List[Dict[str, Any]], start: float, end: float) -> List[Dict[str, Any]]:
    return [
        seg for seg in segments
        if float(seg["end"]) > start and float(seg["start"]) < end
    ]


def _clip_transcript_text(segments: List[Dict[str, Any]], start: float, end: float) -> str:
    return " ".join(str(s["text"]).strip() for s in _clip_segments(segments, start, end) if str(s.get("text", "")).strip())


def _clip_key_quotes(segments: List[Dict[str, Any]], start: float, end: float) -> List[str]:
    inside = _clip_segments(segments, start, end)
    texts: List[str] = []
    seen = set()
    for seg in inside:
        txt = str(seg.get("text") or "").strip()
        if txt and txt not in seen:
            seen.add(txt)
            texts.append(txt)
    if len(texts) <= 3:
        return texts
    first = texts[0]
    last = texts[-1]
    middle = texts[1:-1]
    longest = max(middle, key=len) if middle else ""
    picked = [first]
    if longest and longest not in picked:
        picked.append(longest)
    if last not in picked:
        picked.append(last)
    order = {t: i for i, t in enumerate(texts)}
    picked.sort(key=lambda t: order.get(t, 0))
    return picked[:3]


def _normalize_score(value: Any) -> int:
    try:
        score = float(value)
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(score):
        return 0
    return int(round(max(0.0, min(100.0, score))))


def _format_duration(seconds: float) -> str:
    total = max(0, int(round(float(seconds or 0.0))))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def _build_video_summary(title: str, duration: float, clips: List[Dict[str, Any]], segments: List[Dict[str, Any]]) -> str:
    parts: List[str] = []
    clean_title = " ".join(str(title or "").split()).strip()
    if clean_title:
        parts.append(clean_title)
    if duration > 0:
        parts.append(_format_duration(duration))
    themes = [
        str(c.get("title") or "").strip()
        for c in clips[:3]
        if str(c.get("title") or "").strip() and str(c.get("title") or "").strip().lower() != "highlight"
    ]
    if themes:
        parts.append("Key moments: " + "; ".join(themes))
    elif segments:
        parts.append(str(segments[0].get("text") or "")[:240])
    return " | ".join(p for p in parts if p)[:600] or "Video analysis"


def _build_analysis_payload(
    *,
    analysis_id: str,
    source_type: str,
    source_url: Optional[str],
    local_video_id: Optional[str],
    video_id: Optional[str],
    video_title: str,
    channel: str,
    duration: float,
    heatmap: List[Dict[str, Any]],
    transcript: List[Dict[str, Any]],
    highlights: List[Dict[str, Any]],
    num_clips: int,
    analysis_range: Optional[Dict[str, float]] = None,
    transcript_source: Optional[str] = None,
    clip_bounds: Optional[Tuple[float, float]] = None,
    created_at: Optional[str] = None,
) -> Dict[str, Any]:
    clips: List[Dict[str, Any]] = []
    for idx, hl in enumerate((highlights or [])[:max(1, int(num_clips))]):
        if not isinstance(hl, dict):
            continue
        try:
            start = max(0.0, float(hl.get("start_time", hl.get("start", 0.0))))
            end = float(hl.get("end_time", hl.get("end", start)))
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(start) and math.isfinite(end)):
            continue
        if clip_bounds is not None:
            bound_start, bound_end = clip_bounds
            start = max(start, float(bound_start))
            end = min(end, float(bound_end))
        if duration > 0:
            end = min(end, duration)
        if end <= start:
            continue
        if clip_bounds is not None and end - start < MIN_CLIP_DURATION_S - 1e-9:
            continue
        start = round(start, 3)
        end = round(end, 3)
        title = " ".join(str(hl.get("title") or "").split()).strip()[:200] or f"Highlight {idx + 1}"
        reason = " ".join(str(hl.get("caption") or hl.get("reason") or hl.get("title") or "").split()).strip()[:500]
        if not reason:
            reason = "High-scoring moment selected by the analysis."
        hook_raw = hl.get("peak_time", hl.get("hook_time", start))
        try:
            hook = float(hook_raw)
            if not math.isfinite(hook):
                hook = start
        except (TypeError, ValueError):
            hook = start
        hook = max(start, min(end, hook))
        clips.append({
            "clip_id": f"clip_{len(clips) + 1}",
            "title": title,
            "start": start,
            "end": end,
            "original_start": start,
            "original_end": end,
            "duration": round(end - start, 3),
            "hook_time": round(hook, 3),
            "score": _normalize_score(hl.get("score")),
            "reason": reason,
            "transcript_text": _clip_transcript_text(transcript, start, end),
            "key_quotes": _clip_key_quotes(transcript, start, end),
            "marked": False,
        })
    created = created_at or _now_iso()
    return {
        "analysis_id": analysis_id,
        "source_type": source_type,
        "source_url": source_url,
        "local_video_id": local_video_id,
        "local_video_url": f"/api/analyze/{analysis_id}/source" if source_type == "local" else None,
        "video_id": video_id,
        "video_title": video_title or "Video",
        "channel": channel or "",
        "duration": round(float(duration or 0.0), 3),
        "analysis_range": analysis_range,
        "transcript_source": transcript_source or ("youtube" if source_type == "youtube" else "whisper"),
        "video_summary": _build_video_summary(video_title, duration, clips, transcript),
        "heatmap": heatmap,
        "transcript": transcript,
        "clips": clips,
        "created_at": created,
        "updated_at": created,
    }


def _new_analysis_id() -> str:
    root = _analyses_root()
    for _ in range(10):
        aid = uuid.uuid4().hex[:12]
        if not os.path.exists(os.path.join(root, f"{aid}.json")):
            return aid
    return uuid.uuid4().hex[:16]


def _set_job(job_id: str, **fields: Any) -> None:
    with _analyze_jobs_lock:
        job = _analyze_jobs.get(job_id)
        if job is not None:
            job.update(fields)
            job["job_id"] = job_id


def _as_job_response(job: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "job_id": job.get("job_id") or job.get("id"),
        "status": job.get("status", "queued"),
        "stage": job.get("stage", "queued"),
        "progress": job.get("progress", 0),
        "message": job.get("message", ""),
        "analysis_id": job.get("analysis_id"),
        "error": job.get("error"),
    }


def create_analysis_job(
    *,
    url: str = "",
    local_video_id: Optional[str] = None,
    num_clips: int = 5,
    clip_language_value: Optional[str] = None,
    zero_api: Optional[bool] = None,
    range_start: Any = None,
    range_end: Any = None,
    custom_transcript_id: Optional[str] = None,
) -> Dict[str, Any]:
    app_mod = _app_module()
    clean_url = str(url or "").strip()
    local_id = str(local_video_id or "").strip().lower() or None
    if not local_id and not clean_url:
        raise AnalysisValidationError("Enter a video link or upload a local video.")
    if not isinstance(num_clips, int) or isinstance(num_clips, bool) or num_clips < 1 or num_clips > 15:
        raise AnalysisValidationError("num_clips must be between 1 and 15.")
    if clip_language_value in (None, ""):
        lang = clip_language()
    else:
        lang = normalize_clip_language(clip_language_value)
        if lang is None:
            raise AnalysisValidationError("clip_language must be 'id' or 'en'.")

    parsed_start = _parse_range_value(range_start, "range_start")
    parsed_end = _parse_range_value(range_end, "range_end")
    if parsed_start is not None and parsed_start < 0:
        raise AnalysisValidationError("range_start must not be negative.")
    if parsed_end is not None and parsed_end <= 0:
        raise AnalysisValidationError("range_end must be greater than 0.")
    if parsed_start is not None and parsed_end is not None:
        if parsed_end <= parsed_start:
            raise AnalysisValidationError("range_end must be greater than range_start.")
        if parsed_end - parsed_start < MIN_ANALYSIS_RANGE_S:
            raise AnalysisValidationError("Selected time range must be at least 15 seconds.")

    custom_tid: Optional[str] = None
    if custom_transcript_id not in (None, ""):
        custom_tid = normalize_transcript_id(str(custom_transcript_id))
        load_staged_transcript(custom_tid)

    if local_id:
        app_mod._safe_local_upload_path(local_id)
        if not custom_tid and transcribe_provider() == "youtube" and not free_fast_mode():
            raise AnalysisValidationError(
                "Uploaded local videos have no YouTube captions. Switch Transcription provider in Settings "
                "to Auto, Local Whisper, or a cloud speech-to-text provider."
            )
    else:
        problem = app_mod.external_url_problem(clean_url)
        if problem:
            raise AnalysisValidationError(problem)
        if app_mod.detect_platform(clean_url) != "youtube":
            raise AnalysisValidationError("Analyze & Curate only supports YouTube URLs.")

    job_id = uuid.uuid4().hex[:12]
    cancel_event = threading.Event()
    job = {
        "job_id": job_id,
        "status": "queued",
        "stage": "queued",
        "progress": 0,
        "message": "Queued",
        "analysis_id": None,
        "error": None,
    }
    with _analyze_jobs_lock:
        _analyze_jobs[job_id] = job
        _analyze_cancel_events[job_id] = cancel_event
    params = {
        "url": clean_url,
        "local_video_id": local_id,
        "num_clips": int(num_clips),
        "clip_language": lang,
        "zero_api": zero_api,
        "range_start": parsed_start,
        "range_end": parsed_end,
        "custom_transcript_id": custom_tid,
    }
    threading.Thread(
        target=_run_analysis_job,
        args=(job_id, params, cancel_event),
        daemon=True,
        name=f"luna-analyze-{job_id}",
    ).start()
    return {"job_id": job_id, "status": "queued"}


def get_analysis_job(job_id: str) -> Optional[Dict[str, Any]]:
    with _analyze_jobs_lock:
        job = _analyze_jobs.get(str(job_id))
        if job is None:
            return None
        return _as_job_response(copy.deepcopy(job))


def cancel_analysis_job(job_id: str) -> bool:
    key = str(job_id)
    with _analyze_jobs_lock:
        job = _analyze_jobs.get(key)
        if job is None:
            return False
        event = _analyze_cancel_events.get(key)
        if event is not None:
            event.set()
        if job.get("status") in ("queued", "running"):
            job["status"] = "cancelled"
            job["stage"] = "cancelled"
            job["message"] = "Cancelled"
        return True


def _probe_duration_safe(path: str) -> float:
    try:
        from .pipeline import _probe_local_media_duration

        return float(_probe_local_media_duration(path) or 0.0)
    except Exception:
        return 0.0


def _run_analysis_job(job_id: str, params: Dict[str, Any], cancel_event: threading.Event) -> None:
    work_root = os.path.join(_analyses_root(), "_work")
    work_dir = os.path.join(work_root, job_id)

    def _check_cancel() -> None:
        if cancel_event.is_set():
            raise RuntimeError("CANCELLED_BY_USER")

    try:
        _check_cancel()
        os.makedirs(work_dir, exist_ok=True)
        _set_job(job_id, status="running", stage="metadata", progress=5, message="Reading video metadata...")

        url = params.get("url") or ""
        local_video_id = params.get("local_video_id")
        lang = params.get("clip_language")
        num_clips = int(params.get("num_clips") or 5)
        zero_api = params.get("zero_api")
        range_start = params.get("range_start")
        range_end = params.get("range_end")
        custom_tid = params.get("custom_transcript_id")

        duration = 0.0
        heatmap: List[Dict[str, Any]] = []
        chapters: List[Dict[str, Any]] = []
        source_url = None
        video_id = None
        channel = ""
        video_title = "Video"
        transcript_source = "whisper"
        transcript: Dict[str, Any] = {}

        if local_video_id:
            app_mod = _app_module()
            local_path = app_mod._safe_local_upload_path(local_video_id)
            video_title = os.path.splitext(os.path.basename(local_path))[0] or "Video"
            duration = _probe_duration_safe(local_path)
            source_type = "local"
        else:
            source_type = "youtube"
            source_url = url
            video_id = _extract_youtube_video_id(url)
            meta = probe_youtube_metadata(url) or {}
            video_title = str(meta.get("title") or "YouTube video").strip() or "YouTube video"
            channel = str(meta.get("channel") or meta.get("uploader") or "").strip()
            try:
                duration = float(meta.get("duration") or 0.0)
            except (TypeError, ValueError):
                duration = 0.0
            heatmap = _normalize_heatmap(meta.get("heatmap"))
            raw_chapters = meta.get("chapters") or []
            if isinstance(raw_chapters, list):
                chapters = [c for c in raw_chapters if isinstance(c, dict)]
            _check_cancel()

        if custom_tid:
            try:
                staged = load_staged_transcript(custom_tid)
            except AnalysisNotFoundError as exc:
                raise RuntimeError("Uploaded transcript not found. Please upload it again.") from exc
            transcript_source = "manual_srt" if str(staged.get("format") or "").lower() == "srt" else "manual_txt"
            try:
                staged_duration = float(staged.get("duration") or 0.0)
            except (TypeError, ValueError):
                staged_duration = 0.0
            transcript = {
                "duration": staged_duration,
                "segments": list(staged.get("segments") or []),
            }
            _set_job(job_id, stage="ranking", progress=58, message="Using uploaded transcript...")
        elif local_video_id:
            def on_local_status(stage_name: str) -> None:
                _check_cancel()
                _set_job(
                    job_id,
                    stage="transcribing",
                    progress=28,
                    message="Transcribing local video...",
                )

            _set_job(job_id, stage="transcribing", progress=28, message="Transcribing local video...")
            transcript = transcribe_local(
                local_path,
                video_url=None,
                language=None,
                on_status=on_local_status,
                cancel_event=cancel_event,
            )
            transcript_source = "whisper"
        else:
            _set_job(job_id, stage="transcribing", progress=25, message="Checking YouTube captions...")
            transcript = fetch_native_transcript_only(url, out_dir=work_dir, language=None)
            if transcript and transcript.get("segments"):
                transcript_source = "youtube"
            else:
                _check_cancel()
                if transcribe_provider() == "youtube":
                    raise RuntimeError(
                        "No YouTube captions found for this video. Switch Transcription provider in Settings "
                        "to Auto, Local Whisper, or a cloud speech-to-text provider."
                    )
                unavailable = speech_to_text_unavailable_reason()
                if unavailable:
                    raise RuntimeError(unavailable)
                _set_job(job_id, stage="transcribing", progress=30, message="Downloading audio for transcription...")
                audio_path = download_audio_only(url, out_dir=work_dir)
                _check_cancel()

                def on_remote_status(stage_name: str) -> None:
                    _check_cancel()
                    if stage_name == "transcript_found":
                        _set_job(job_id, stage="transcribing", progress=45, message="Transcript ready")
                    elif stage_name.startswith("transcribing"):
                        label = stage_name.replace("transcribing_", "").replace("_", " ").title()
                        _set_job(
                            job_id,
                            stage="transcribing",
                            progress=40,
                            message=f"Transcribing audio ({label})...",
                        )
                    else:
                        _set_job(job_id, stage="transcribing", progress=35, message="Transcribing audio...")

                transcript = transcribe_local(
                    audio_path,
                    video_url=url,
                    language=None,
                    on_status=on_remote_status,
                    cancel_event=cancel_event,
                )
                transcript_source = "whisper"

        _check_cancel()
        segments = _normalize_transcript(transcript or {})
        if not segments:
            if custom_tid:
                raise RuntimeError("Uploaded transcript contains no usable segments.")
            raise RuntimeError("Whisper produced no segments. The video may have no detectable speech.")
        try:
            transcript_duration = float((transcript or {}).get("duration") or 0.0)
        except (TypeError, ValueError):
            transcript_duration = 0.0
        last_end = float(segments[-1]["end"]) if segments else 0.0
        duration = max(duration, transcript_duration, last_end)

        analysis_range: Optional[Dict[str, float]] = None
        clip_bounds: Optional[Tuple[float, float]] = None
        scoped_segments = segments
        scoped_heatmap = heatmap
        if range_start is not None or range_end is not None:
            eff_start = float(range_start) if range_start is not None else 0.0
            eff_end = float(range_end) if range_end is not None else float(duration)
            if duration > 0 and eff_start >= duration:
                raise RuntimeError("Start time exceeds video duration.")
            if duration > 0 and eff_end > duration:
                eff_end = float(duration)
            if eff_end - eff_start < MIN_ANALYSIS_RANGE_S - 1e-9:
                raise RuntimeError("Selected time range is shorter than 15 seconds.")
            scoped_segments = _clip_segments(segments, eff_start, eff_end)
            if not scoped_segments:
                raise RuntimeError("No speech segments found in the selected time range.")
            scoped_heatmap = [
                block for block in heatmap
                if float(block["end"]) > eff_start and float(block["start"]) < eff_end
            ]
            analysis_range = {"start": round(eff_start, 3), "end": round(eff_end, 3)}
            clip_bounds = (eff_start, eff_end)

        _set_job(job_id, stage="ranking", progress=58, message="Finding highlight moments...")
        _check_cancel()

        hl_kwargs: Dict[str, Any] = {}
        if scoped_heatmap:
            hl_kwargs["heatmap"] = scoped_heatmap
        if video_title:
            hl_kwargs["video_title"] = video_title
        if channel:
            hl_kwargs["video_channel"] = channel
        if chapters:
            hl_kwargs["chapters"] = chapters
        hl_transcript: Dict[str, Any] = dict(transcript) if isinstance(transcript, dict) else {}
        hl_transcript["segments"] = scoped_segments
        hl_transcript["duration"] = duration
        result = get_highlights(
            hl_transcript,
            num_clips=num_clips,
            clip_language=lang,
            cancel_event=cancel_event,
            zero_api=zero_api,
            min_clip_s=20.0,
            max_clip_s=70.0,
            polish_boundaries=True,
            **hl_kwargs,
        )
        _check_cancel()

        analysis_id = _new_analysis_id()
        analysis = _build_analysis_payload(
            analysis_id=analysis_id,
            source_type=source_type,
            source_url=source_url,
            local_video_id=local_video_id,
            video_id=video_id,
            video_title=video_title,
            channel=channel,
            duration=duration,
            heatmap=heatmap,
            transcript=segments,
            highlights=(result or {}).get("highlights") or [],
            num_clips=num_clips,
            analysis_range=analysis_range,
            transcript_source=transcript_source,
            clip_bounds=clip_bounds,
        )
        _check_cancel()
        _set_job(job_id, stage="saving", progress=92, message="Saving analysis...")
        save_analysis(analysis, analysis_id)
        if custom_tid:
            try:
                staged_path = transcript_file_path(custom_tid)
                if os.path.isfile(staged_path):
                    os.remove(staged_path)
            except (OSError, AnalysisValidationError):
                pass
        _set_job(
            job_id,
            status="completed",
            stage="done",
            progress=100,
            message="Analysis complete",
            analysis_id=analysis_id,
            error=None,
        )
    except Exception as exc:
        cancelled = cancel_event.is_set() or str(exc) == "CANCELLED_BY_USER"
        if cancelled:
            _set_job(job_id, status="cancelled", stage="cancelled", message="Cancelled", error=None)
        else:
            message = str(exc) or exc.__class__.__name__
            _set_job(job_id, status="failed", stage="failed", message=message, error=message)
    finally:
        if os.path.isdir(work_dir):
            shutil.rmtree(work_dir, ignore_errors=True)
        try:
            if os.path.isdir(work_root) and not os.listdir(work_root):
                os.rmdir(work_root)
        except OSError:
            pass


def list_analysis_history(q: str = "") -> List[Dict[str, Any]]:
    root = _analyses_root()
    if not os.path.isdir(root):
        return []
    query = str(q or "").strip().lower()
    items: List[Dict[str, Any]] = []
    for name in sorted(os.listdir(root)):
        if not name.endswith(".json"):
            continue
        aid = name[:-5]
        if not ANALYSIS_ID_RE.fullmatch(aid):
            continue
        try:
            data = _read_analysis_file(os.path.join(root, name))
        except Exception:
            continue
        clips = [c for c in (data.get("clips") or []) if isinstance(c, dict)]
        matched_snippets: List[str] = []
        if query:
            candidates: List[str] = []
            candidates.append(str(data.get("video_title") or ""))
            candidates.append(str(data.get("video_summary") or ""))
            for clip in clips:
                candidates.append(str(clip.get("title") or ""))
                candidates.append(str(clip.get("reason") or ""))
                candidates.append(str(clip.get("transcript_text") or ""))
                for quote in clip.get("key_quotes") or []:
                    candidates.append(str(quote))
            for seg in data.get("transcript") or []:
                if isinstance(seg, dict):
                    candidates.append(str(seg.get("text") or ""))
            hit = False
            for text in candidates:
                low = text.lower()
                if query in low:
                    hit = True
                    clean = " ".join(text.split())
                    if clean and clean not in matched_snippets:
                        matched_snippets.append(clean[:240])
                    if len(matched_snippets) >= 5:
                        break
            if not hit:
                continue
        items.append({
            "analysis_id": data.get("analysis_id") or aid,
            "video_title": data.get("video_title") or "Video",
            "source_type": data.get("source_type") or "youtube",
            "video_id": data.get("video_id"),
            "duration": data.get("duration", 0),
            "analysis_range": data.get("analysis_range"),
            "transcript_source": data.get("transcript_source")
            or ("youtube" if data.get("source_type") == "youtube" else "whisper"),
            "clip_count": len(clips),
            "marked_count": sum(1 for c in clips if c.get("marked")),
            "created_at": data.get("created_at") or "",
            "matched_snippets": matched_snippets,
        })
    items.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    return items


def _find_clip(analysis: Dict[str, Any], clip_id: str) -> Dict[str, Any]:
    target = normalize_clip_id(clip_id)
    for clip in analysis.get("clips") or []:
        if isinstance(clip, dict) and clip.get("clip_id") == target:
            return clip
    raise ClipNotFoundError("Clip not found.")


def patch_analysis_clip(analysis_id: str, clip_id: str, updates: Dict[str, Any]) -> Dict[str, Any]:
    analysis = load_analysis(analysis_id)
    clip = _find_clip(analysis, clip_id)
    duration = float(analysis.get("duration") or 0.0)
    original_start = float(clip.get("original_start", clip.get("start", 0.0)))
    original_end = float(clip.get("original_end", clip.get("end", 0.0)))

    def _num(value: Any, field: str) -> float:
        try:
            num = float(value)
        except (TypeError, ValueError) as exc:
            raise AnalysisValidationError(f"{field} must be a number.") from exc
        if not math.isfinite(num):
            raise AnalysisValidationError(f"{field} must be a finite number.")
        return num

    start = _num(updates["start"], "start") if updates.get("start") is not None else float(clip.get("start", 0.0))
    end = _num(updates["end"], "end") if updates.get("end") is not None else float(clip.get("end", 0.0))
    if start < 0:
        raise AnalysisValidationError("start must be >= 0.")
    if abs(start - original_start) > MAX_TRIM_DELTA_S + 1e-9:
        raise AnalysisValidationError("start can only move up to 120 seconds from the original start.")
    if abs(end - original_end) > MAX_TRIM_DELTA_S + 1e-9:
        raise AnalysisValidationError("end can only move up to 120 seconds from the original end.")
    if duration > 0 and end > duration + 1e-9:
        raise AnalysisValidationError("end must not exceed the video duration.")
    if end - start < MIN_CLIP_DURATION_S - 1e-9:
        raise AnalysisValidationError("Clip duration must be at least 1 second.")

    start = round(start, 3)
    end = round(end, 3)
    clip["start"] = start
    clip["end"] = end
    clip["duration"] = round(end - start, 3)
    clip["transcript_text"] = _clip_transcript_text(analysis.get("transcript") or [], start, end)
    if updates.get("marked") is not None:
        clip["marked"] = bool(updates["marked"])
    if updates.get("title") is not None:
        title = " ".join(str(updates["title"]).split()).strip()[:200]
        clip["title"] = title or "Highlight"
    analysis["updated_at"] = _now_iso()
    save_analysis(analysis, analysis.get("analysis_id") or analysis_id)
    return copy.deepcopy(clip)


def _fmt_ts(seconds: float) -> str:
    total = max(0, int(float(seconds or 0.0)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _srt_ts(seconds: float) -> str:
    total_ms = max(0, int(round(float(seconds or 0.0) * 1000)))
    hours, rem = divmod(total_ms, 3600000)
    minutes, rem = divmod(rem, 60000)
    secs, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def export_analysis(
    analysis_id: str,
    fmt: str = "timestamps",
    scope: str = "all",
    ts_style: str = "only",
) -> Tuple[str, str, str]:
    fmt = str(fmt or "timestamps").strip().lower()
    scope = str(scope or "all").strip().lower()
    ts_style = str(ts_style or "only").strip().lower()
    if fmt not in ALLOWED_EXPORT_FORMATS:
        raise AnalysisValidationError("format must be timestamps, markdown, json, or srt.")
    if scope not in ALLOWED_EXPORT_SCOPES:
        raise AnalysisValidationError("scope must be all or marked.")
    if ts_style not in ALLOWED_TS_STYLES:
        raise AnalysisValidationError("ts_style must be only, with_title, or youtube_chapters.")

    analysis = load_analysis(analysis_id)
    all_clips = [c for c in (analysis.get("clips") or []) if isinstance(c, dict)]
    clips = [c for c in all_clips if c.get("marked")] if scope == "marked" else all_clips
    safe_title = re.sub(r"[^A-Za-z0-9_-]+", "_", str(analysis.get("video_title") or "analysis")).strip("_")[:60] or "analysis"

    if fmt == "timestamps":
        lines: List[str] = []
        for clip in clips:
            title = str(clip.get("title") or "Highlight").strip()
            start = _fmt_ts(float(clip.get("start") or 0.0))
            end = _fmt_ts(float(clip.get("end") or 0.0))
            if ts_style == "only":
                lines.append(f"{start} - {end}")
            elif ts_style == "with_title":
                lines.append(f"{start} - {end} - {title}")
            else:
                lines.append(f"{start} {title}")
        return ("\n".join(lines) + ("\n" if lines else ""), "text/plain; charset=utf-8", f"{safe_title}_timestamps.txt")

    if fmt == "srt":
        blocks: List[str] = []
        for idx, clip in enumerate(clips, start=1):
            start = _srt_ts(float(clip.get("start") or 0.0))
            end = _srt_ts(float(clip.get("end") or 0.0))
            title = str(clip.get("title") or "").strip()
            text = str(clip.get("transcript_text") or "").strip() or title or "Clip"
            cue = f"{title}\n{text}" if title and title != text else text
            blocks.append(f"{idx}\n{start} --> {end}\n{cue}\n")
        return ("\n".join(blocks), "application/x-subrip; charset=utf-8", f"{safe_title}.srt")

    if fmt == "markdown":
        lines = [f"# {analysis.get('video_title') or 'Video Analysis'}", ""]
        if scope == "marked":
            summary = (
                _build_video_summary(
                    analysis.get("video_title") or "",
                    float(analysis.get("duration") or 0.0),
                    clips,
                    [],
                )
                if clips
                else ""
            )
        else:
            summary = str(analysis.get("video_summary") or "").strip()
        if summary:
            lines.extend([summary, ""])
        for idx, clip in enumerate(clips, start=1):
            title = str(clip.get("title") or f"Highlight {idx}")
            start = _fmt_ts(float(clip.get("start") or 0.0))
            end = _fmt_ts(float(clip.get("end") or 0.0))
            lines.append(f"## {idx}. {title}")
            lines.append("")
            lines.append(
                f"- **Time:** {start} - {end} ({float(clip.get('duration') or 0.0):.1f}s)"
                f" | **Score:** {int(clip.get('score') or 0)}"
                f" | **Marked:** {'yes' if clip.get('marked') else 'no'}"
            )
            reason = str(clip.get("reason") or "").strip()
            if reason:
                lines.append(f"- **Reason:** {reason}")
            transcript_text = str(clip.get("transcript_text") or "").strip()
            if transcript_text:
                lines.extend(["", transcript_text])
            quotes = [str(q).strip() for q in (clip.get("key_quotes") or []) if str(q).strip()]
            if quotes:
                lines.extend(["", "**Key quotes:**"])
                for quote in quotes:
                    lines.append(f"> {quote}")
            lines.append("")
        content = "\n".join(lines).rstrip() + "\n"
        return (content, "text/markdown; charset=utf-8", f"{safe_title}.md")

    exported = copy.deepcopy(analysis)
    exported["clips"] = copy.deepcopy(clips)
    if scope == "marked":
        exported["video_summary"] = (
            _build_video_summary(
                analysis.get("video_title") or "",
                float(analysis.get("duration") or 0.0),
                clips,
                [],
            )
            if clips
            else ""
        )
    return (json.dumps(exported, ensure_ascii=False, indent=2), "application/json; charset=utf-8", f"{safe_title}.json")


def _cut_clean_clip(source_path: str, out_path: str, start_sec: float, end_sec: float, cancel_event: Optional[threading.Event] = None) -> None:
    duration = max(0.05, float(end_sec) - float(start_sec))
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-ss", f"{max(0.0, float(start_sec)):.3f}",
        "-t", f"{duration:.3f}",
        "-i", source_path,
        *_get_encoder_flags(),
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        "-pix_fmt", "yuv420p",
        out_path,
    ]
    _run_ffmpeg(cmd, timeout=max(60.0, duration * 4.0 + 120.0), cancel_event=cancel_event)


def download_raw_clip(analysis_id: str, clip_id: str, start: float, end: float) -> Dict[str, Any]:
    analysis = load_analysis(analysis_id)
    clip = _find_clip(analysis, clip_id)
    duration = float(analysis.get("duration") or 0.0)
    try:
        s = float(start)
        e = float(end)
    except (TypeError, ValueError) as exc:
        raise AnalysisValidationError("start and end must be numbers.") from exc
    if not (math.isfinite(s) and math.isfinite(e)):
        raise AnalysisValidationError("start and end must be finite numbers.")
    if s < 0:
        raise AnalysisValidationError("start must be >= 0.")
    if e <= s:
        raise AnalysisValidationError("end must be greater than start.")
    if duration > 0 and e > duration + 1e-9:
        raise AnalysisValidationError("end must not exceed the video duration.")
    if abs(s - float(clip.get("original_start", clip.get("start", s)))) > MAX_TRIM_DELTA_S + 1e-9:
        raise AnalysisValidationError("start can only move up to 120 seconds from the original start.")
    if abs(e - float(clip.get("original_end", clip.get("end", e)))) > MAX_TRIM_DELTA_S + 1e-9:
        raise AnalysisValidationError("end can only move up to 120 seconds from the original end.")

    aid = normalize_analysis_id(analysis.get("analysis_id") or analysis_id)
    cid = normalize_clip_id(clip.get("clip_id") or clip_id)
    filename = f"{cid}_{int(round(s))}_{int(round(e))}.mp4"
    if not RAW_FILENAME_RE.fullmatch(filename) or ".." in filename:
        raise AnalysisValidationError("Invalid raw clip filename.")
    raw_dir = raw_dir_path(aid)
    os.makedirs(raw_dir, exist_ok=True)
    out_path = os.path.join(raw_dir, filename)
    if not _is_inside(out_path, raw_dir):
        raise AnalysisValidationError("Invalid raw clip path.")
    tmp_out = os.path.join(raw_dir, f".{uuid.uuid4().hex[:10]}.mp4")
    work_dir = os.path.join(analysis_dir_path(aid), "_work", uuid.uuid4().hex[:10])
    try:
        if analysis.get("source_type") == "local":
            app_mod = _app_module()
            local_id = analysis.get("local_video_id")
            if not local_id:
                raise AnalysisValidationError("Local source video is missing.")
            try:
                source_path = app_mod._safe_local_upload_path(local_id)
            except ValueError as exc:
                raise AnalysisValidationError(str(exc)) from exc
            _cut_clean_clip(source_path, tmp_out, s, e)
        else:
            source_url = str(analysis.get("source_url") or "").strip()
            if not source_url:
                raise AnalysisValidationError("Source URL is missing.")
            os.makedirs(work_dir, exist_ok=True)
            sections = download_clip_sections(
                source_url,
                [(s, e)],
                fmt="1080",
                out_dir=work_dir,
                duration=duration,
                padding=0.0,
            )
            if not sections:
                raise RuntimeError("No source section was downloaded for this clip.")
            section = sections[0]
            section_path = str(section.get("path") or "")
            if not section_path or not os.path.isfile(section_path):
                raise RuntimeError("Downloaded source section is missing.")
            offset = float(section.get("start") or 0.0)
            rel_start = max(0.0, s - offset)
            rel_end = max(rel_start + 0.1, e - offset)
            _cut_clean_clip(section_path, tmp_out, rel_start, rel_end)
        if not os.path.isfile(tmp_out) or os.path.getsize(tmp_out) <= 0:
            raise RuntimeError("Raw clip render produced no output.")
        os.replace(tmp_out, out_path)
    finally:
        if os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except OSError:
                pass
        if os.path.isdir(work_dir):
            shutil.rmtree(work_dir, ignore_errors=True)
    return {
        "ok": True,
        "clip_id": cid,
        "filename": filename,
        "download_url": f"/api/analyze/{aid}/raw/{filename}",
    }


def resolve_raw_file(analysis_id: str, filename: str) -> str:
    aid = normalize_analysis_id(analysis_id)
    name = str(filename or "")
    if (
        not name
        or name != os.path.basename(name)
        or "/" in name
        or "\\" in name
        or ".." in name
        or not RAW_FILENAME_RE.fullmatch(name)
        or not name.lower().endswith(".mp4")
    ):
        raise AnalysisValidationError("Invalid raw clip filename.")
    # Ensure the analysis exists so arbitrary IDs cannot probe the filesystem.
    load_analysis(aid)
    raw_dir = raw_dir_path(aid)
    path = os.path.join(raw_dir, name)
    if not _is_inside(path, raw_dir):
        raise AnalysisValidationError("Invalid raw clip path.")
    if not os.path.isfile(path):
        raise AnalysisNotFoundError("Raw clip not found.")
    return path


def resolve_local_source(analysis_id: str) -> str:
    analysis = load_analysis(analysis_id)
    if analysis.get("source_type") != "local":
        raise AnalysisValidationError("This analysis does not have a local source video.")
    local_id = analysis.get("local_video_id")
    if not local_id:
        raise AnalysisNotFoundError("Local source video was not found.")
    app_mod = _app_module()
    try:
        return app_mod._safe_local_upload_path(local_id)
    except ValueError as exc:
        raise AnalysisNotFoundError(str(exc)) from exc


def _set_render_job(job_id: str, **fields: Any) -> None:
    with _render_jobs_lock:
        job = _render_jobs.get(job_id)
        if job is not None:
            job.update(fields)
            job["job_id"] = job_id


def _as_render_job_response(job: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "job_id": job.get("job_id") or job.get("id"),
        "status": job.get("status", "queued"),
        "progress": job.get("progress", 0),
        "stage": job.get("stage", "queued"),
        "results": copy.deepcopy(job.get("results") or []),
        "workspace_id": job.get("workspace_id"),
        "error": job.get("error"),
        "render_mode": job.get("render_mode") or "individual",
        "branding_applied": bool(job.get("branding_applied")),
        "use_face_detect": bool(job.get("use_face_detect")),
        "framing_mode": job.get("framing_mode") or "auto",
    }


def _sanitize_compilation_title(raw: Any, fallback_base: Any) -> str:
    def _clean(value: Any) -> str:
        text = "".join(
            ch if ord(ch) >= 32 and ord(ch) != 127 else " "
            for ch in str(value or "")
        )
        text = text.replace("/", " ").replace("\\", " ")
        text = re.sub(r"\.{2,}", ".", text)
        return " ".join(text.split()).strip()

    title = _clean(raw)[:120].strip(" .")
    if not title:
        base = _clean(fallback_base)[:100].strip(" .")
        title = f"{base} Compilation" if base else "Compilation"
    return (title[:120].strip() or "Compilation")


def _sanitize_compilation_filename(title: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", str(title or "")).strip("_")[:80]
    return f"{safe or 'compilation'}.mp4"


def _clip_duration_s(clip: Dict[str, Any]) -> float:
    try:
        value = float(clip.get("duration") or 0.0)
    except (TypeError, ValueError):
        value = 0.0
    if not math.isfinite(value) or value <= 0:
        try:
            value = float(clip.get("end") or 0.0) - float(clip.get("start") or 0.0)
        except (TypeError, ValueError):
            value = 0.0
    if not math.isfinite(value) or value <= 0:
        return 0.0
    return value


def _probe_stream_duration_s(path: str) -> float:
    try:
        res = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", path,
            ],
            capture_output=True, text=True, timeout=8, check=False,
        )
        if res.returncode == 0:
            lines = [line.strip() for line in (res.stdout or "").splitlines() if line.strip()]
            if lines:
                value = float(lines[-1])
                if math.isfinite(value) and value > 0:
                    return value
    except Exception:
        pass
    return 0.0


def _concat_rendered_clips(
    clip_paths: List[str],
    out_path: str,
    cancel_event: Optional[threading.Event] = None,
) -> str:
    if not clip_paths:
        raise RuntimeError("No clips to merge.")
    for path in clip_paths:
        if not path or not os.path.isfile(path) or os.path.getsize(path) <= 0:
            raise RuntimeError("One of the clips to merge is missing or empty.")
    count = len(clip_paths)
    has_audio = [bool(_probe_has_audio(path)) for path in clip_paths]
    any_audio = any(has_audio)
    input_args: List[str] = []
    for path in clip_paths:
        input_args.extend(["-i", path])
    graph_parts: List[str] = []
    concat_inputs: List[str] = []
    for idx, path in enumerate(clip_paths):
        graph_parts.append(
            f"[{idx}:v:0]setpts=PTS-STARTPTS,"
            "scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1,fps=30,format=yuv420p"
            f"[v{idx}]"
        )
        if not any_audio:
            concat_inputs.append(f"[v{idx}]")
            continue
        if has_audio[idx]:
            graph_parts.append(
                f"[{idx}:a:0]asetpts=PTS-STARTPTS,aresample=async=1:first_pts=0,"
                f"aformat=sample_rates=48000:channel_layouts=stereo[a{idx}]"
            )
        else:
            duration = _probe_stream_duration_s(path) or 1.0
            graph_parts.append(
                "anullsrc=r=48000:cl=stereo,"
                f"atrim=start=0:end={duration:.3f},asetpts=PTS-STARTPTS,"
                f"aformat=sample_rates=48000:channel_layouts=stereo[a{idx}]"
            )
        concat_inputs.append(f"[v{idx}][a{idx}]")
    if any_audio:
        filter_complex = (
            ";".join(graph_parts)
            + ";"
            + "".join(concat_inputs)
            + f"concat=n={count}:v=1:a=1[vout][aout]"
        )
    else:
        filter_complex = (
            ";".join(graph_parts)
            + ";"
            + "".join(concat_inputs)
            + f"concat=n={count}:v=1:a=0[vout]"
        )
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        *input_args,
        "-filter_complex", filter_complex,
        "-map", "[vout]",
    ]
    if any_audio:
        cmd.extend(["-map", "[aout]"])
    cmd.extend(_get_encoder_flags())
    if any_audio:
        cmd.extend(["-c:a", "aac", "-b:a", "192k"])
    else:
        cmd.append("-an")
    cmd.extend(["-pix_fmt", "yuv420p", "-movflags", "+faststart", out_path])
    _run_ffmpeg(cmd, timeout=7200.0, cancel_event=cancel_event)
    if not os.path.isfile(out_path) or os.path.getsize(out_path) <= 0:
        raise RuntimeError("Merged compilation produced no output.")
    return out_path


def _prepare_render_branding(raw: Any) -> Dict[str, Any]:
    try:
        cfg = branding_postprocess.normalize_branding(raw)
    except branding_postprocess.BrandingValidationError as exc:
        raise AnalysisValidationError(str(exc)) from exc
    pass_active = branding_postprocess.is_custom_branding_active(cfg)
    rename_active = branding_postprocess.filename_rename_active(cfg)
    fonts: Dict[str, str] = {}

    def _font(font_id: str) -> str:
        try:
            path = branding_assets.resolve_font_path(font_id)
        except branding_assets.AssetValidationError as exc:
            raise AnalysisValidationError(str(exc)) from exc
        except branding_assets.AssetNotFoundError as exc:
            raise AnalysisValidationError("Selected font was not found.") from exc
        fonts[font_id] = path
        return path

    if cfg["headline"]["enabled"]:
        _font(cfg["headline"]["font_id"])
    if cfg["watermark"]["enabled"] and cfg["watermark"]["mode"] == "text":
        _font(cfg["watermark"]["font_id"])
    if pass_active and cfg["subtitle"]["enabled"]:
        _font(cfg["subtitle"]["font_id"])

    logo_path = None
    if cfg["watermark"]["enabled"] and cfg["watermark"]["mode"] == "image":
        try:
            logo_path = branding_assets.validate_watermark_asset(cfg["watermark"]["asset_id"])
        except branding_assets.AssetValidationError as exc:
            raise AnalysisValidationError(str(exc)) from exc
        except branding_assets.AssetNotFoundError as exc:
            raise AnalysisNotFoundError("Selected watermark logo was not found. Please upload it again.") from exc

    sfx_path = None
    if cfg["audio"]["hook_sfx_enabled"]:
        try:
            sfx_path = branding_assets.validate_sfx_asset(cfg["audio"]["hook_sfx_asset_id"])
        except branding_assets.AssetValidationError as exc:
            raise AnalysisValidationError(str(exc)) from exc
        except branding_assets.AssetNotFoundError as exc:
            raise AnalysisNotFoundError("Selected Hook SFX was not found. Please upload it again.") from exc

    def _font_resolver(font_id: str) -> str:
        if font_id in fonts:
            return fonts[font_id]
        return _font(font_id)

    return {
        "config": cfg,
        "pass_active": pass_active,
        "rename_active": rename_active,
        "font_resolver": _font_resolver,
        "logo_path": logo_path,
        "sfx_path": sfx_path,
    }


def create_render_job(
    analysis_id: str,
    clip_ids: List[str],
    aspect_ratio: str = "9:16",
    workspace_name: str = "Analyze Picks",
    render_mode: str = "individual",
    compilation_title: Optional[str] = None,
    branding: Optional[Dict[str, Any]] = None,
    use_face_detect: bool = False,
    framing_mode: str = "auto",
) -> Dict[str, Any]:
    analysis = load_analysis(analysis_id)
    prepared_branding = _prepare_render_branding(branding) if branding is not None else None
    aid = normalize_analysis_id(analysis.get("analysis_id") or analysis_id)
    mode = str(render_mode or "individual").strip().lower()
    if mode not in ALLOWED_RENDER_MODES:
        raise AnalysisValidationError("render_mode must be 'individual' or 'merged'.")
    if not isinstance(clip_ids, list) or not clip_ids:
        raise AnalysisValidationError("Select at least one clip to render.")
    wanted: List[str] = []
    for cid in clip_ids:
        clean = normalize_clip_id(str(cid))
        if clean not in wanted:
            wanted.append(clean)
    if mode == "merged":
        if len(wanted) < MIN_MERGED_CLIPS:
            raise AnalysisValidationError("Select at least 2 clips to merge.")
        if len(wanted) > MAX_MERGED_CLIPS:
            raise AnalysisValidationError("Merged compilation supports at most 15 clips.")
    available = {
        str(c.get("clip_id")): c
        for c in (analysis.get("clips") or [])
        if isinstance(c, dict)
    }
    missing = [cid for cid in wanted if cid not in available]
    if missing:
        raise ClipNotFoundError(f"Clip not found: {missing[0]}")
    if mode == "merged":
        total_duration = sum(_clip_duration_s(available[cid]) for cid in wanted)
        if total_duration > MAX_MERGED_DURATION_S + 1e-9:
            raise AnalysisValidationError("Merged compilation duration must not exceed 1800 seconds.")
        title = _sanitize_compilation_title(compilation_title, analysis.get("video_title") or "Video")
    else:
        title = None
    ratio = str(aspect_ratio or "9:16").strip()
    if ratio not in ALLOWED_ASPECT_RATIOS:
        raise AnalysisValidationError("Unsupported aspect ratio.")
    eff_fd, eff_mode = normalize_framing_options(ratio, use_face_detect, framing_mode)
    ws = str(workspace_name or "Analyze Picks").strip()[:80] or "Analyze Picks"
    if ws in (".", "..") or "/" in ws or "\\" in ws:
        raise AnalysisValidationError("Invalid workspace name.")

    job_id = uuid.uuid4().hex[:12]
    job = {
        "job_id": job_id,
        "status": "queued",
        "progress": 0,
        "stage": "queued",
        "results": [],
        "workspace_id": None,
        "error": None,
        "render_mode": mode,
        "branding_applied": False,
        "use_face_detect": eff_fd,
        "framing_mode": eff_mode,
    }
    with _render_jobs_lock:
        _render_jobs[job_id] = job
    threading.Thread(
        target=_run_render_job,
        args=(job_id, aid, wanted, ratio, ws, mode, title, prepared_branding, eff_fd, eff_mode),
        daemon=True,
        name=f"luna-analyze-render-{job_id}",
    ).start()
    return {"job_id": job_id, "status": "queued"}


def get_render_job(job_id: str) -> Optional[Dict[str, Any]]:
    with _render_jobs_lock:
        job = _render_jobs.get(str(job_id))
        if job is None:
            return None
        return _as_render_job_response(copy.deepcopy(job))


def _prepare_render_source(
    job_id: str,
    analysis: Dict[str, Any],
    highlights: List[Dict[str, Any]],
    app_mod: Any,
    work_dir: str,
    render_root: str,
) -> Tuple[bool, str]:
    os.makedirs(render_root, exist_ok=True)
    is_local = analysis.get("source_type") == "local"
    if is_local:
        local_id = analysis.get("local_video_id")
        if not local_id:
            raise RuntimeError("Local source video is missing.")
        try:
            source_path = app_mod._safe_local_upload_path(local_id)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        _set_render_job(job_id, stage="rendering", progress=25)
        return is_local, source_path
    source_url = str(analysis.get("source_url") or "").strip()
    if not source_url:
        raise RuntimeError("Source URL is missing.")
    os.makedirs(work_dir, exist_ok=True)
    _set_render_job(job_id, stage="downloading", progress=15)
    spans = [(h["start_time"], h["end_time"]) for h in highlights]
    sections = download_clip_sections(
        source_url,
        spans,
        fmt="1080",
        out_dir=work_dir,
        duration=float(analysis.get("duration") or 0.0),
        padding=0.0,
    )
    if not sections:
        raise RuntimeError("No source sections were downloaded for the selected clips.")
    for hl in highlights:
        hs, he = hl["start_time"], hl["end_time"]
        match = next(
            (
                sec for sec in sections
                if float(sec.get("start") or 0.0) <= hs + 0.75
                and float(sec.get("end") or 0.0) >= he - 0.75
            ),
            None,
        )
        if match is None:
            raise RuntimeError("Downloaded sections did not cover all selected clips.")
        hl["_section_path"] = match["path"]
        hl["_section_offset"] = float(match.get("start") or 0.0)
    _set_render_job(job_id, stage="rendering", progress=35)
    return is_local, sections[0]["path"]


def _render_transcript_segments(analysis: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [
        {"start": float(s.get("start") or 0.0), "end": float(s.get("end") or 0.0), "text": str(s.get("text") or "")}
        for s in (analysis.get("transcript") or [])
        if isinstance(s, dict)
    ]


def _save_render_files_to_vault(
    *,
    app_mod: Any,
    job_id: str,
    workspace_name: str,
    analysis: Dict[str, Any],
    is_local: bool,
    aspect_ratio: str,
    files_for_proj: List[Dict[str, Any]],
    burned_captions: bool = False,
    framing_mode: str = "auto",
) -> Any:
    save_kwargs = {
        "action": "ai_clip",
        "platform": "local" if is_local else "youtube",
        "source_title": analysis.get("video_title") or "Analyze Picks",
        "files_to_save": files_for_proj,
        "source_url": analysis.get("source_url"),
        "channel": analysis.get("channel") or None,
        "transcribe_provider": None,
        "aspect_ratio": aspect_ratio,
        "transcript": {"segments": analysis.get("transcript") or []},
        "scoring_mode": "analyze",
        "download_mode": "analyze",
        "framing_mode": framing_mode,
        "hook_5s": False,
        "burn_captions": bool(burned_captions),
    }
    try:
        return app_mod._save_project_to_vault(
            workspace_name=workspace_name,
            **save_kwargs,
        )
    except ValueError as exc:
        if "already exists" not in str(exc):
            raise
        alt_name = f"{workspace_name} {job_id[:4]}"
        return app_mod._save_project_to_vault(
            workspace_name=alt_name,
            **save_kwargs,
        )


def _fallback_frame_size(aspect_ratio: str) -> Tuple[int, int]:
    return {
        "9:16": (1080, 1920),
        "3:4": (1080, 1440),
        "1:1": (1080, 1080),
        "16:9": (1920, 1080),
        "original": (1920, 1080),
    }.get(str(aspect_ratio or "9:16"), (1080, 1920))


def _unique_render_filename(name: str, used: set) -> str:
    if name not in used:
        used.add(name)
        return name
    stem, ext = os.path.splitext(name)
    counter = 2
    while f"{stem}_{counter}{ext}" in used:
        counter += 1
    candidate = f"{stem}_{counter}{ext}"
    used.add(candidate)
    return candidate


def _move_render_output(src: str, dst: str, render_root: str) -> str:
    filename = os.path.basename(dst)
    if not filename or filename in (".", "..") or os.path.basename(filename) != filename:
        raise RuntimeError("Invalid render output filename.")
    if not _is_inside(dst, render_root):
        raise RuntimeError("Invalid render output path.")
    if os.path.abspath(src) != os.path.abspath(dst):
        os.replace(src, dst)
    return dst


def _run_render_job(
    job_id: str,
    analysis_id: str,
    clip_ids: List[str],
    aspect_ratio: str,
    workspace_name: str,
    render_mode: str = "individual",
    compilation_title: Optional[str] = None,
    branding: Optional[Dict[str, Any]] = None,
    use_face_detect: bool = False,
    framing_mode: str = "auto",
) -> None:
    if render_mode == "merged":
        _run_merged_render_job(
            job_id,
            analysis_id,
            clip_ids,
            aspect_ratio,
            workspace_name,
            compilation_title,
            branding,
            use_face_detect,
            framing_mode,
        )
        return
    app_mod = _app_module()
    render_root = os.path.join(analysis_dir_path(analysis_id), "renders", job_id)
    work_dir = os.path.join(render_root, "_src")
    branding_cfg = branding.get("config") if branding else None
    pass_active = bool(branding and branding.get("pass_active"))
    rename_active = bool(branding and branding.get("rename_active"))
    subtitle_enabled = bool(pass_active and branding_cfg and branding_cfg["subtitle"]["enabled"])
    temp_paths: List[str] = []
    try:
        _set_render_job(job_id, status="running", stage="preparing", progress=5)
        analysis = load_analysis(analysis_id)
        by_id = {
            str(c.get("clip_id")): c
            for c in (analysis.get("clips") or [])
            if isinstance(c, dict)
        }
        selected = [by_id[cid] for cid in clip_ids if cid in by_id]
        if not selected:
            raise RuntimeError("No selected clips were found in the analysis.")

        highlights: List[Dict[str, Any]] = []
        for clip in selected:
            highlights.append({
                "start_time": float(clip.get("start") or 0.0),
                "end_time": float(clip.get("end") or 0.0),
                "title": str(clip.get("title") or "Highlight"),
                "score": int(clip.get("score") or 0),
                "caption": str(clip.get("reason") or clip.get("title") or "Highlight"),
            })
        os.makedirs(render_root, exist_ok=True)
        is_local, source_path = _prepare_render_source(
            job_id,
            analysis,
            highlights,
            app_mod,
            work_dir,
            render_root,
        )
        transcript_segments = None if pass_active else _render_transcript_segments(analysis)
        render_progress_max = 65 if pass_active else 80

        def on_progress(done: int, total: int) -> None:
            pct = 40 + (done / max(1, total)) * (render_progress_max - 40)
            _set_render_job(job_id, stage="rendering", progress=round(pct, 1))

        shorts = crop_highlights_local(
            source_path,
            highlights,
            aspect_ratio=aspect_ratio,
            out_dir=render_root,
            use_face_detect=use_face_detect,
            on_progress=on_progress,
            transcript_segments=transcript_segments,
            framing_mode=framing_mode,
            target_quality="1080",
        )

        results: List[Dict[str, Any]] = []
        files_for_proj: List[Dict[str, Any]] = []
        used_names: set = set()
        frame_w, frame_h = _fallback_frame_size(aspect_ratio)
        for idx, item in enumerate(shorts):
            if not isinstance(item, dict):
                continue
            clip_path = item.get("clip_url")
            clip = selected[idx] if idx < len(selected) else selected[0]
            if not clip_path or not os.path.isfile(clip_path):
                continue
            clip_title = str(item.get("title") or clip.get("title") or "Highlight")
            result_title = clip_title
            output_path = clip_path
            if pass_active:
                if branding_cfg["headline"]["enabled"]:
                    override = (branding_cfg["headline"].get("clip_titles") or {}).get(str(clip.get("clip_id")))
                    headline_title = str(override).strip() if override and str(override).strip() else clip_title
                else:
                    headline_title = clip_title
                clip_start = float(item.get("start_time", clip.get("start") or 0.0))
                clip_end = float(item.get("end_time", clip.get("end") or (clip_start + _clip_duration_s(clip))))
                clip_dur = max(0.05, clip_end - clip_start)
                _set_render_job(
                    job_id,
                    stage="branding",
                    progress=round(70 + ((idx + 0.5) / max(1, len(shorts))) * 16, 1),
                )
                brand_out = os.path.join(render_root, f".brand_{uuid.uuid4().hex[:10]}.mp4")
                temp_paths.append(brand_out)
                branding_postprocess.apply_branding_postprocess(
                    clip_path,
                    brand_out,
                    branding_cfg,
                    title=headline_title,
                    clip_start=clip_start,
                    clip_end=clip_end,
                    clip_duration=clip_dur,
                    transcript_segments=analysis.get("transcript") or [],
                    mode="individual",
                    frame_w=frame_w,
                    frame_h=frame_h,
                    logo_path=branding.get("logo_path"),
                    sfx_path=branding.get("sfx_path"),
                    font_resolver=branding.get("font_resolver"),
                )
                output_path = brand_out
            if rename_active:
                filename = _unique_render_filename(
                    branding_postprocess.build_individual_filename(idx + 1, result_title, branding_cfg["filename"]),
                    used_names,
                )
            else:
                filename = os.path.basename(clip_path)
                used_names.add(filename)
            final_path = os.path.join(render_root, filename)
            if not _is_inside(final_path, render_root):
                raise RuntimeError("Invalid render output path.")
            final_path = _move_render_output(output_path, final_path, render_root)
            if pass_active and os.path.abspath(clip_path) != os.path.abspath(final_path):
                temp_paths.append(clip_path)
            results.append({
                "clip_id": clip.get("clip_id"),
                "title": result_title,
                "filename": filename,
                "start_time": item.get("start_time", clip.get("start")),
                "end_time": item.get("end_time", clip.get("end")),
                "score": item.get("score", clip.get("score")),
                "url": f"/output/_analyses/{analysis_id}/renders/{job_id}/{filename}",
            })
            files_for_proj.append({
                "file_path": final_path,
                "title": result_title,
                "type": "video",
                "score": item.get("score", clip.get("score")),
                "caption": str(clip.get("reason") or clip.get("title") or "Highlight"),
                "start_time": item.get("start_time", clip.get("start")),
                "end_time": item.get("end_time", clip.get("end")),
                "aspect_ratio": aspect_ratio,
                "burned_captions": subtitle_enabled,
                "hook_5s": False,
            })
        if not results:
            raise RuntimeError("All selected clips failed to render.")

        _set_render_job(job_id, stage="saving", progress=88)
        saved_proj = None
        if files_for_proj:
            saved_proj = _save_render_files_to_vault(
                app_mod=app_mod,
                job_id=job_id,
                workspace_name=workspace_name,
                analysis=analysis,
                is_local=is_local,
                aspect_ratio=aspect_ratio,
                files_for_proj=files_for_proj,
                burned_captions=subtitle_enabled,
                framing_mode=framing_mode,
            )
            if saved_proj:
                vault_urls = {
                    f.get("filename"): f.get("url")
                    for f in (saved_proj.get("_saved_files") or saved_proj.get("files") or [])
                    if isinstance(f, dict)
                }
                for res in results:
                    if vault_urls.get(res.get("filename")):
                        res["url"] = vault_urls[res["filename"]]

        _set_render_job(
            job_id,
            status="completed",
            stage="done",
            progress=100,
            results=results,
            workspace_id=saved_proj.get("project_id") if isinstance(saved_proj, dict) else None,
            error=None,
            branding_applied=bool(pass_active or rename_active),
        )
    except Exception as exc:
        _set_render_job(
            job_id,
            status="failed",
            stage="failed",
            error=str(exc) or exc.__class__.__name__,
        )
    finally:
        for path in temp_paths:
            try:
                if path and os.path.isfile(path):
                    os.remove(path)
            except OSError:
                pass
        if os.path.isdir(work_dir):
            shutil.rmtree(work_dir, ignore_errors=True)


def _run_merged_render_job(
    job_id: str,
    analysis_id: str,
    clip_ids: List[str],
    aspect_ratio: str,
    workspace_name: str,
    compilation_title: Optional[str] = None,
    branding: Optional[Dict[str, Any]] = None,
    use_face_detect: bool = False,
    framing_mode: str = "auto",
) -> None:
    app_mod = _app_module()
    render_root = os.path.join(analysis_dir_path(analysis_id), "renders", job_id)
    work_dir = os.path.join(render_root, "_src")
    branding_cfg = branding.get("config") if branding else None
    pass_active = bool(branding and branding.get("pass_active"))
    rename_active = bool(branding and branding.get("rename_active"))
    subtitle_enabled = bool(pass_active and branding_cfg and branding_cfg["subtitle"]["enabled"])
    intermediate_paths: List[str] = []
    temp_paths: List[str] = []
    try:
        _set_render_job(job_id, status="running", stage="preparing", progress=5)
        analysis = load_analysis(analysis_id)
        by_id = {
            str(c.get("clip_id")): c
            for c in (analysis.get("clips") or [])
            if isinstance(c, dict)
        }
        selected = [by_id[cid] for cid in clip_ids if cid in by_id]
        if len(selected) != len(clip_ids):
            raise RuntimeError("One or more selected clips were not found in the analysis.")
        highlights: List[Dict[str, Any]] = []
        for clip in selected:
            highlights.append({
                "start_time": float(clip.get("start") or 0.0),
                "end_time": float(clip.get("end") or 0.0),
                "title": str(clip.get("title") or "Highlight"),
                "score": int(clip.get("score") or 0),
                "caption": str(clip.get("reason") or clip.get("title") or "Highlight"),
            })
        os.makedirs(render_root, exist_ok=True)
        is_local, source_path = _prepare_render_source(
            job_id,
            analysis,
            highlights,
            app_mod,
            work_dir,
            render_root,
        )
        transcript_segments = None if pass_active else _render_transcript_segments(analysis)
        render_progress_max = 55 if pass_active else 70

        def on_progress(done: int, total: int) -> None:
            pct = 35 + (done / max(1, total)) * (render_progress_max - 35)
            _set_render_job(job_id, stage="rendering", progress=round(pct, 1))

        shorts = crop_highlights_local(
            source_path,
            highlights,
            aspect_ratio=aspect_ratio,
            out_dir=render_root,
            use_face_detect=use_face_detect,
            on_progress=on_progress,
            transcript_segments=transcript_segments,
            framing_mode=framing_mode,
            target_quality="1080",
        )
        if not isinstance(shorts, list) or len(shorts) != len(highlights):
            raise RuntimeError("Failed to render all selected clips for merged compilation.")
        clip_paths: List[str] = []
        for idx, clip in enumerate(selected):
            item = shorts[idx] if idx < len(shorts) else None
            if not isinstance(item, dict):
                raise RuntimeError(f"Failed to render clip {clip.get('clip_id')} for merged compilation.")
            clip_path = item.get("clip_url")
            if not clip_path or not os.path.isfile(clip_path) or os.path.getsize(clip_path) <= 0:
                reason = item.get("error") or "render produced no output"
                raise RuntimeError(
                    f"Failed to render clip {clip.get('clip_id')} for merged compilation: {reason}"
                )
            clip_paths.append(clip_path)
            intermediate_paths.append(clip_path)

        title = _sanitize_compilation_title(compilation_title, analysis.get("video_title") or "Video")
        if rename_active:
            out_filename = branding_postprocess.build_merged_filename(title, branding_cfg["filename"])
        else:
            out_filename = _sanitize_compilation_filename(title)
            existing_names = {os.path.basename(p).lower() for p in clip_paths}
            if out_filename.lower() in existing_names:
                out_filename = f"merged_{out_filename}"
        out_path = os.path.join(render_root, out_filename)
        if not _is_inside(out_path, render_root):
            raise RuntimeError("Invalid merged compilation path.")

        durations = [
            (_probe_stream_duration_s(p) or _clip_duration_s(clip))
            for p, clip in zip(clip_paths, selected)
        ] if pass_active else [_clip_duration_s(clip) for clip in selected]
        starts = [float(clip.get("start") or 0.0) for clip in selected]
        ends = [float(clip.get("end") or 0.0) for clip in selected]

        if pass_active:
            _set_render_job(job_id, stage="merging", progress=65)
            clean_path = os.path.join(render_root, f".merge_{uuid.uuid4().hex[:10]}.mp4")
            temp_paths.append(clean_path)
            _concat_rendered_clips(clip_paths, clean_path)
            _set_render_job(job_id, stage="branding", progress=82)
            brand_out = os.path.join(render_root, f".brand_{uuid.uuid4().hex[:10]}.mp4")
            temp_paths.append(brand_out)
            spans = [
                {
                    "start": float(clip.get("start") or 0.0),
                    "end": float(clip.get("end") or 0.0),
                    "duration": durations[i],
                }
                for i, clip in enumerate(selected)
            ]
            frame_w, frame_h = _fallback_frame_size(aspect_ratio)
            branding_postprocess.apply_branding_postprocess(
                clean_path,
                brand_out,
                branding_cfg,
                title=title,
                subtitle_spans=spans,
                transcript_segments=analysis.get("transcript") or [],
                mode="merged",
                clip_duration=sum(durations),
                frame_w=frame_w,
                frame_h=frame_h,
                logo_path=branding.get("logo_path"),
                sfx_path=branding.get("sfx_path"),
                font_resolver=branding.get("font_resolver"),
            )
            _move_render_output(brand_out, out_path, render_root)
            _set_render_job(job_id, stage="branding", progress=92)
        else:
            _set_render_job(job_id, stage="merging", progress=75)
            _concat_rendered_clips(clip_paths, out_path)
            _set_render_job(job_id, stage="merging", progress=88)

        result = {
            "clip_id": "merged",
            "title": title,
            "filename": out_filename,
            "start_time": min(starts) if starts else 0.0,
            "end_time": max(ends) if ends else 0.0,
            "duration": round(sum(durations), 3),
            "merged_clip_ids": list(clip_ids),
            "url": f"/output/_analyses/{analysis_id}/renders/{job_id}/{out_filename}",
        }
        files_for_proj = [{
            "file_path": out_path,
            "title": title,
            "type": "video",
            "score": max((int(c.get("score") or 0) for c in selected), default=0),
            "caption": f"Merged compilation of {len(selected)} clips",
            "start_time": result["start_time"],
            "end_time": result["end_time"],
            "aspect_ratio": aspect_ratio,
            "burned_captions": subtitle_enabled,
            "hook_5s": False,
        }]

        _set_render_job(job_id, stage="saving", progress=94)
        saved_proj = _save_render_files_to_vault(
            app_mod=app_mod,
            job_id=job_id,
            workspace_name=workspace_name,
            analysis=analysis,
            is_local=is_local,
            aspect_ratio=aspect_ratio,
            files_for_proj=files_for_proj,
            burned_captions=subtitle_enabled,
            framing_mode=framing_mode,
        )
        if saved_proj:
            vault_urls = {
                f.get("filename"): f.get("url")
                for f in (saved_proj.get("_saved_files") or saved_proj.get("files") or [])
                if isinstance(f, dict)
            }
            if vault_urls.get(result["filename"]):
                result["url"] = vault_urls[result["filename"]]

        _set_render_job(
            job_id,
            status="completed",
            stage="done",
            progress=100,
            results=[result],
            workspace_id=saved_proj.get("project_id") if isinstance(saved_proj, dict) else None,
            error=None,
            branding_applied=bool(pass_active or rename_active),
        )
    except Exception as exc:
        _set_render_job(
            job_id,
            status="failed",
            stage="failed",
            error=str(exc) or exc.__class__.__name__,
        )
    finally:
        for path in intermediate_paths:
            try:
                if path and os.path.isfile(path):
                    os.remove(path)
            except OSError:
                pass
        for path in temp_paths:
            try:
                if path and os.path.isfile(path):
                    os.remove(path)
            except OSError:
                pass
        if os.path.isdir(work_dir):
            shutil.rmtree(work_dir, ignore_errors=True)
