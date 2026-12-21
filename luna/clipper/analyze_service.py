# SPDX-License-Identifier: AGPL-3.0-or-later
# This file is part of Luna. See LICENSE and NOTICE at the repository root.
#
# P0 Analyze-Only, pre-render curation and export concepts are adapted from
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
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from .clipper import _get_encoder_flags, _run_ffmpeg, crop_highlights_local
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
ANALYSIS_ID_RE = re.compile(r"^[0-9a-f]{8,32}$")
CLIP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
RAW_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,160}$")
MAX_TRIM_DELTA_S = 120.0
MIN_CLIP_DURATION_S = 1.0
ALLOWED_ASPECT_RATIOS = frozenset({"9:16", "3:4", "1:1", "16:9", "original"})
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
        return _read_analysis_file(path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise AnalysisValidationError(f"Could not read analysis: {exc}") from exc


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
        if duration > 0:
            end = min(end, duration)
        if end <= start:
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
            "clip_id": f"clip_{idx + 1}",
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

    if local_id:
        app_mod._safe_local_upload_path(local_id)
        if transcribe_provider() == "youtube" and not free_fast_mode():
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

        duration = 0.0
        heatmap: List[Dict[str, Any]] = []
        chapters: List[Dict[str, Any]] = []
        source_url = None
        video_id = None
        channel = ""
        video_title = "Video"

        if local_video_id:
            app_mod = _app_module()
            local_path = app_mod._safe_local_upload_path(local_video_id)
            video_title = os.path.splitext(os.path.basename(local_path))[0] or "Video"
            duration = _probe_duration_safe(local_path)
            source_type = "local"

            def on_local_status(stage_name: str) -> None:
                _check_cancel()
                _set_job(
                    job_id,
                    stage="transcribing",
                    progress=28,
                    message="Transcribing local video...",
                )

            transcript = transcribe_local(
                local_path,
                video_url=None,
                language=None,
                on_status=on_local_status,
                cancel_event=cancel_event,
            )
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

            _set_job(job_id, stage="transcribing", progress=25, message="Checking YouTube captions...")
            transcript = fetch_native_transcript_only(url, out_dir=work_dir, language=None)
            if not (transcript and transcript.get("segments")):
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

        _check_cancel()
        segments = _normalize_transcript(transcript or {})
        if not segments:
            raise RuntimeError("Whisper produced no segments. The video may have no detectable speech.")
        try:
            transcript_duration = float((transcript or {}).get("duration") or 0.0)
        except (TypeError, ValueError):
            transcript_duration = 0.0
        last_end = float(segments[-1]["end"]) if segments else 0.0
        duration = max(duration, transcript_duration, last_end)

        _set_job(job_id, stage="ranking", progress=58, message="Finding highlight moments...")
        _check_cancel()

        hl_kwargs: Dict[str, Any] = {}
        if heatmap:
            hl_kwargs["heatmap"] = heatmap
        if video_title:
            hl_kwargs["video_title"] = video_title
        if channel:
            hl_kwargs["video_channel"] = channel
        if chapters:
            hl_kwargs["chapters"] = chapters
        result = get_highlights(
            transcript or {},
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
        )
        _check_cancel()
        _set_job(job_id, stage="saving", progress=92, message="Saving analysis...")
        save_analysis(analysis, analysis_id)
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
    }


def create_render_job(
    analysis_id: str,
    clip_ids: List[str],
    aspect_ratio: str = "9:16",
    workspace_name: str = "Analyze Picks",
) -> Dict[str, Any]:
    analysis = load_analysis(analysis_id)
    aid = normalize_analysis_id(analysis.get("analysis_id") or analysis_id)
    if not isinstance(clip_ids, list) or not clip_ids:
        raise AnalysisValidationError("Select at least one clip to render.")
    wanted: List[str] = []
    for cid in clip_ids:
        clean = normalize_clip_id(str(cid))
        if clean not in wanted:
            wanted.append(clean)
    available = {
        str(c.get("clip_id")): c
        for c in (analysis.get("clips") or [])
        if isinstance(c, dict)
    }
    missing = [cid for cid in wanted if cid not in available]
    if missing:
        raise ClipNotFoundError(f"Clip not found: {missing[0]}")
    ratio = str(aspect_ratio or "9:16").strip()
    if ratio not in ALLOWED_ASPECT_RATIOS:
        raise AnalysisValidationError("Unsupported aspect ratio.")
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
    }
    with _render_jobs_lock:
        _render_jobs[job_id] = job
    threading.Thread(
        target=_run_render_job,
        args=(job_id, aid, wanted, ratio, ws),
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


def _run_render_job(job_id: str, analysis_id: str, clip_ids: List[str], aspect_ratio: str, workspace_name: str) -> None:
    app_mod = _app_module()
    render_root = os.path.join(analysis_dir_path(analysis_id), "renders", job_id)
    work_dir = os.path.join(render_root, "_src")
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
        else:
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
            source_path = sections[0]["path"]
            _set_render_job(job_id, stage="rendering", progress=35)

        transcript_segments = [
            {"start": float(s.get("start") or 0.0), "end": float(s.get("end") or 0.0), "text": str(s.get("text") or "")}
            for s in (analysis.get("transcript") or [])
            if isinstance(s, dict)
        ]

        def on_progress(done: int, total: int) -> None:
            pct = 40 + (done / max(1, total)) * 40
            _set_render_job(job_id, stage="rendering", progress=round(pct, 1))

        shorts = crop_highlights_local(
            source_path,
            highlights,
            aspect_ratio=aspect_ratio,
            out_dir=render_root,
            use_face_detect=False,
            on_progress=on_progress,
            transcript_segments=transcript_segments,
            framing_mode="auto",
            target_quality="1080",
        )

        results: List[Dict[str, Any]] = []
        files_for_proj: List[Dict[str, Any]] = []
        for idx, item in enumerate(shorts):
            if not isinstance(item, dict):
                continue
            clip_path = item.get("clip_url")
            clip = selected[idx] if idx < len(selected) else selected[0]
            if not clip_path or not os.path.isfile(clip_path):
                continue
            filename = os.path.basename(clip_path)
            results.append({
                "clip_id": clip.get("clip_id"),
                "title": str(item.get("title") or clip.get("title") or "Highlight"),
                "filename": filename,
                "start_time": item.get("start_time", clip.get("start")),
                "end_time": item.get("end_time", clip.get("end")),
                "score": item.get("score", clip.get("score")),
                "url": f"/output/_analyses/{analysis_id}/renders/{job_id}/{filename}",
            })
            files_for_proj.append({
                "file_path": clip_path,
                "title": str(item.get("title") or clip.get("title") or "Highlight"),
                "type": "video",
                "score": item.get("score", clip.get("score")),
                "caption": str(clip.get("reason") or clip.get("title") or "Highlight"),
                "start_time": item.get("start_time", clip.get("start")),
                "end_time": item.get("end_time", clip.get("end")),
                "aspect_ratio": aspect_ratio,
                "burned_captions": False,
                "hook_5s": False,
            })
        if not results:
            raise RuntimeError("All selected clips failed to render.")

        _set_render_job(job_id, stage="saving", progress=85)
        saved_proj = None
        if files_for_proj:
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
                "framing_mode": "auto",
                "hook_5s": False,
                "burn_captions": False,
            }
            try:
                saved_proj = app_mod._save_project_to_vault(
                    workspace_name=workspace_name,
                    **save_kwargs,
                )
            except ValueError as exc:
                if "already exists" not in str(exc):
                    raise
                alt_name = f"{workspace_name} {job_id[:4]}"
                saved_proj = app_mod._save_project_to_vault(
                    workspace_name=alt_name,
                    **save_kwargs,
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
        )
    except Exception as exc:
        _set_render_job(
            job_id,
            status="failed",
            stage="failed",
            error=str(exc) or exc.__class__.__name__,
        )
    finally:
        if os.path.isdir(work_dir):
            shutil.rmtree(work_dir, ignore_errors=True)
