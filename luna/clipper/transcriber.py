# SPDX-License-Identifier: MIT
# This file is part of Luna's clip pipeline. See luna/clipper/LICENSE and
# THIRD_PARTY_NOTICES.md for the upstream notice.

"""Local transcription via faster-whisper.

Reads a local media file and returns the same shape the highlight generator
expects: {duration, segments[start, end, text]}.
"""
import html
import json
import os
import random
import re
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from ..cookies import youtube_cookie_file
from .clipper import _run_ffmpeg
from .text_boundaries import is_sentence_ending_token
from .fast_http import caption_api_options
from .config import (
    ROOT_DIR,
    network_proxy,
    requests_proxies,
    gemini_model,
    local_output_dir,
    local_whisper_device,
    local_whisper_vad_filter,
    local_whisper_vad_parameters,
    require_gemini_key,
    resolve_local_whisper_model,
    transcribe_provider,
)

# Ignore short shared prefixes ("I", "the") when trimming repeated auto-caption lines.
ROLLING_CAPTION_MIN_OVERLAP = 8


def _transcript_cache_path(media_path: str, provider: str = "", language: Optional[str] = None) -> Path:
    """Return the .srt cache path inside output/_cache/, namespaced by provider and language."""
    cache_dir = Path(local_output_dir()) / "_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    provider_key = (provider or "unknown").strip() or "unknown"
    lang_key = (language or "auto").strip() or "auto"
    return cache_dir / f"{Path(media_path).stem}.{provider_key}.{lang_key}.srt"


def _format_srt_timestamp(seconds: float) -> str:
    total_ms = max(0, int(round(seconds * 1000)))
    ms = total_ms % 1000
    total_s = total_ms // 1000
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _parse_srt_timestamp(value: str) -> float:
    """Parse SRT/VTT times: HH:MM:SS,mmm or MM:SS.mmm, with . or , as separator."""
    match = re.fullmatch(r"(?:(\d{1,2}):)?(\d{1,2}):(\d{1,2})[.,](\d{1,3})", value.strip())
    if not match:
        raise ValueError(f"Invalid SRT timestamp: {value!r}")
    hours = int(match.group(1) or 0)
    minutes, seconds = int(match.group(2)), int(match.group(3))
    fraction = match.group(4).ljust(3, "0")
    return hours * 3600 + minutes * 60 + seconds + int(fraction) / 1000.0


# YouTube auto-captions emit [\xa0__\xa0] for censored profanity and bracketed sound tags ([musik], [tertawa], etc.).
_REACTION_TAG_PATTERNS: Tuple[Tuple[re.Pattern, str], ...] = (
    (re.compile(r"\[\s*(?:berteriak|teriak|jerit|scream(?:ing)?|shout(?:ing)?|yell(?:ing)?)\s*\]", re.IGNORECASE), "scream"),
    (re.compile(r"\[\s*(?:tertawa|tawa|ketawa|laugh(?:ter|ing)?|giggle|chuckle)\s*\]", re.IGNORECASE), "laugh"),
    (re.compile(r"\[\s*(?:bersorak|sorak|tepuk\s*tangan|cheer(?:ing)?|applause|clap(?:ping)?)\s*\]", re.IGNORECASE), "cheer"),
    (re.compile(r"\[\s*(?:terkesiap|kaget|gasp(?:ing)?)\s*\]", re.IGNORECASE), "gasp"),
)

_YT_CENSOR_TAG_RE = re.compile(r"\[\s*_+\s*\]")
_YT_SOUND_TAG_RE = re.compile(
    r"\[\s*(?:"
    r"musik|music|lagu|singing|bernyanyi|nyanyi|"
    r"tertawa|tawa|ketawa|laugh(?:ter|ing)?|giggle|chuckle|"
    r"berteriak|teriak|jerit|scream(?:ing)?|shout(?:ing)?|yell(?:ing)?|"
    r"bersorak|sorak|tepuk\s*tangan|cheer(?:ing)?|applause|clap(?:ping)?|"
    r"mendengus|menghela\s*napas|terkesiap|terengah[- ]?engah|berdehem|batuk|erangan|bersin|menangis|"
    r"sigh(?:ing|s)?|gasp(?:ing)?|groan(?:ing)?|cough(?:ing)?|sneeze|cry(?:ing)?|snort(?:ing)?|pant(?:ing)?|"
    r"lonceng|bell|buzzer|horn|beeping|beep|static|silence|inaudible|unintelligible|foreign|"
    r"sound\s*effect|sfx|noise|booing"
    r")\s*\]",
    re.IGNORECASE,
)
_STRAY_BRACKET_UNDERSCORE_RE = re.compile(r"(?:^|\s)[\[\]_]+(?=\s|$)")
_SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([,.;:!?])")


def _extract_reaction_tags(raw_text: str) -> List[str]:
    """Extract normalized reaction event kinds from raw caption text before sanitization."""
    if not raw_text or "[" not in raw_text:
        return []
    found: List[str] = []
    for pat, kind in _REACTION_TAG_PATTERNS:
        for _ in pat.finditer(raw_text):
            found.append(kind)
    return found


def _clean_caption_text(text: str) -> str:
    """Strip subtitle markup, YouTube profanity placeholders ([ __ ]), and ASR sound tags."""
    text = html.unescape(str(text or ""))
    text = re.sub(r"\{\\[^}]*\}", "", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = _YT_CENSOR_TAG_RE.sub(" ", text)
    text = _YT_SOUND_TAG_RE.sub(" ", text)
    text = text.replace("\r", " ").replace("\n", " ").replace("\xa0", " ")
    text = _STRAY_BRACKET_UNDERSCORE_RE.sub(" ", text)
    text = " ".join(text.split())
    text = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", text)
    # Drop pure punctuation stubs left behind when an entire cue was a censored/sound tag
    if text and not any(ch.isalnum() for ch in text):
        return ""
    return text


def _trim_word_overlap(previous_text: str, current_text: str) -> str:
    """Trim repeated prefix or 2-line rolling suffix-prefix overlap from current_text."""
    if len(previous_text) >= ROLLING_CAPTION_MIN_OVERLAP and current_text.startswith(previous_text):
        return current_text[len(previous_text) :].strip()

    prev_words = previous_text.split()
    curr_words = current_text.split()
    max_k = min(len(prev_words), len(curr_words))
    for k in range(max_k, 1, -1):
        if prev_words[-k:] == curr_words[:k]:
            overlap_chars = sum(len(w) for w in curr_words[:k]) + (k - 1)
            if overlap_chars >= ROLLING_CAPTION_MIN_OVERLAP:
                return " ".join(curr_words[k:]).strip()
    return current_text


def _clamp_segment_overlaps(segments: List[Dict]) -> List[Dict]:
    """Ensure caption segments are sorted, strictly non-overlapping, and drop tiny scroll stubs."""
    ordered = sorted(
        (
            {
                "start": max(0.0, round(float(s["start"]), 3)),
                "end": max(0.0, round(float(s["end"]), 3)),
                "text": str(s.get("text", "")).strip(),
            }
            for s in segments
            if str(s.get("text", "")).strip() and float(s.get("end", 0.0)) > float(s.get("start", 0.0))
        ),
        key=lambda item: (item["start"], item["end"]),
    )
    cleaned: List[Dict] = []
    for seg in ordered:
        if cleaned and seg["start"] < cleaned[-1]["end"]:
            cleaned[-1]["end"] = seg["start"]
            if cleaned[-1]["end"] - cleaned[-1]["start"] < 0.06:
                cleaned.pop()
        if seg["end"] - seg["start"] >= 0.05:
            cleaned.append(seg)
    return cleaned


def _dedupe_rolling_captions(segments: List[Dict]) -> List[Dict]:
    """YouTube rolling captions repeat the previous line; keep only the new tail with no overlap."""
    deduped: List[Dict] = []
    for segment in segments:
        text = str(segment.get("text", "")).strip()
        if not text:
            continue
        seg_start = max(0.0, float(segment.get("start", 0.0)))
        seg_end = max(seg_start, float(segment.get("end", seg_start)))
        if deduped:
            previous = deduped[-1]
            previous_text = previous["text"]
            if text == previous_text:
                # Ignore 10-50ms scroll transition duplicates; otherwise extend continuous window
                if seg_end - seg_start <= 0.08 and seg_start >= previous["end"] - 0.02:
                    continue
                previous["end"] = max(previous["end"], seg_end)
                continue
            if len(text) >= ROLLING_CAPTION_MIN_OVERLAP and previous_text.startswith(text):
                # Current cue only repeats part of what is already on screen
                continue
            text = _trim_word_overlap(previous_text, text)
        if text and seg_end > seg_start:
            deduped.append({"start": seg_start, "end": seg_end, "text": text})
    return _clamp_segment_overlaps(deduped)


def _words_cache_path(srt_path: Path) -> Path:
    """Return the companion .words.json cache path for a transcript .srt file."""
    return srt_path.with_suffix(".words.json")


def _normalize_word_items(raw_words: List) -> List[Dict]:
    """Normalize provider word-timestamp records into [{start, end, text}]."""
    words: List[Dict] = []
    for item in raw_words or []:
        if isinstance(item, dict):
            kind = item.get("type")
            if kind is not None and kind != "word":
                continue
            text = str(item.get("word") if item.get("word") is not None else (item.get("text") or "")).strip()
            raw_s = item.get("start")
            raw_e = item.get("end")
        else:
            text = str(getattr(item, "word", None) or getattr(item, "text", None) or "").strip()
            raw_s = getattr(item, "start", None)
            raw_e = getattr(item, "end", None)
        if not text or raw_s is None:
            continue
        try:
            start = max(0.0, float(raw_s))
            end = max(start, float(raw_e if raw_e is not None else start))
        except (TypeError, ValueError):
            continue
        words.append({"start": round(start, 3), "end": round(end, 3), "text": text})
    words.sort(key=lambda w: (w["start"], w["end"]))
    return words


def _tighten_segments_with_words(segments: List[Dict], words: List[Dict]) -> List[Dict]:
    """Trim Whisper segment leading/trailing silence using word-level timestamps."""
    if not segments or not words:
        return segments
    tightened: List[Dict] = []
    w_idx = 0
    total_w = len(words)
    for seg_idx, seg in enumerate(segments):
        seg_s = float(seg.get("start", 0.0))
        seg_e = float(seg.get("end", seg_s))
        next_seg_s = float(segments[seg_idx + 1].get("start", seg_e + 1.0)) if seg_idx + 1 < len(segments) else float("inf")
        text = str(seg.get("text", "")).strip()
        if not text:
            continue
        # Advance cursor past words clearly before this segment
        while w_idx < total_w and words[w_idx]["end"] < seg_s - 0.12:
            w_idx += 1
        matched: List[Dict] = []
        scan = w_idx
        while scan < total_w:
            w = words[scan]
            mid = 0.5 * (w["start"] + w["end"])
            # Do not steal the opening word belonging to the next segment
            if next_seg_s < float("inf") and mid >= next_seg_s and w["start"] >= seg_e - 0.02:
                break
            if mid > seg_e + 0.12 and w["start"] > seg_e + 0.05:
                break
            if mid >= seg_s - 0.12 or w["end"] >= seg_s:
                matched.append(w)
            scan += 1
        if matched:
            w_idx = scan
            new_s = matched[0]["start"]
            new_e = max(new_s + 0.05, matched[-1]["end"])
            if tightened and new_s < tightened[-1]["end"]:
                tightened[-1]["end"] = round(max(tightened[-1]["start"] + 0.05, min(tightened[-1]["end"], new_s)), 3)
            tightened.append({"start": round(new_s, 3), "end": round(new_e, 3), "text": text})
        else:
            tightened.append({"start": round(seg_s, 3), "end": round(max(seg_s + 0.05, seg_e), 3), "text": text})
    return tightened


def _words_to_segments(
    words: List[Dict],
    *,
    pause_gap: float = 0.55,
    max_seg_s: float = 8.5,
    max_chars: int = 150,
) -> List[Dict]:
    """Build clean sentence-aligned segments from word timestamps (splitting on sentence punctuation and pauses)."""
    if not words:
        return []
    segments: List[Dict] = []
    buf: List[str] = []
    seg_s: Optional[float] = None
    seg_e: Optional[float] = None

    def flush() -> None:
        nonlocal buf, seg_s, seg_e
        text = " ".join(buf).strip()
        if text and seg_s is not None and seg_e is not None:
            segments.append({"start": round(seg_s, 3), "end": round(max(seg_s + 0.05, seg_e), 3), "text": text})
        buf, seg_s, seg_e = [], None, None

    for w in words:
        ws, we, wt = float(w["start"]), float(w["end"]), str(w["text"]).strip()
        if not wt:
            continue
        if seg_s is not None and seg_e is not None:
            gap = ws - seg_e
            if gap >= pause_gap or (we - seg_s > max_seg_s):
                flush()
        if seg_s is None:
            seg_s = ws
        seg_e = we if seg_e is None else max(seg_e, we)
        buf.append(wt)
        if is_sentence_ending_token(wt) or len(" ".join(buf)) >= max_chars:
            flush()
    flush()
    return segments


def _write_srt_cache(
    media_path: str, transcript: Dict, provider: str = "", language: Optional[str] = None
) -> Path:
    cache_path = _transcript_cache_path(media_path, provider, language)
    lines = []
    for idx, segment in enumerate(transcript.get("segments", []), start=1):
        start = _format_srt_timestamp(float(segment["start"]))
        end = _format_srt_timestamp(float(segment["end"]))
        text = str(segment.get("text", "")).strip().replace("\r", "").replace("\n", " ")
        lines.append(str(idx))
        lines.append(f"{start} --> {end}")
        lines.append(text)
        lines.append("")

    # a half-written cache would otherwise be loaded as a real transcript next run
    fd, tmp_name = tempfile.mkstemp(prefix=f"{cache_path.name}.", suffix=".tmp", dir=str(cache_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        os.replace(tmp_path, cache_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()

    raw_words = transcript.get("words")
    if isinstance(raw_words, list) and raw_words:
        words_path = _words_cache_path(cache_path)
        wfd, wtmp_name = tempfile.mkstemp(prefix=f"{words_path.name}.", suffix=".tmp", dir=str(words_path.parent))
        wtmp_path = Path(wtmp_name)
        try:
            with os.fdopen(wfd, "w", encoding="utf-8") as wf:
                payload = {"words": raw_words}
                if transcript.get("provider"):
                    payload["provider"] = str(transcript["provider"])
                if transcript.get("reactions"):
                    payload["reactions"] = list(transcript["reactions"])
                json.dump(payload, wf, ensure_ascii=False)
            os.replace(wtmp_path, words_path)
        finally:
            if wtmp_path.exists():
                wtmp_path.unlink()
    return cache_path


def _load_srt_cache(cache_path: Path) -> Dict:
    content = cache_path.read_text(encoding="utf-8-sig").strip()
    if not content:
        return {"duration": 0.0, "segments": []}

    segments = []
    for block in re.split(r"\n\s*\n", content):
        lines = [line.strip("\ufeff") for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        if "-->" not in lines[0] and len(lines) > 1 and "-->" in lines[1]:
            lines = lines[1:]
        if not lines or "-->" not in lines[0]:
            continue
        start_raw, end_raw = [part.strip() for part in lines[0].split("-->", 1)]
        # auto-captions arrive with <i>/<font> tags, ASS overrides and stray arrows
        text = _clean_caption_text("\n".join(line for line in lines[1:] if "-->" not in line))
        if not text:
            continue
        segments.append(
            {
                "start": _parse_srt_timestamp(start_raw),
                "end": _parse_srt_timestamp(end_raw),
                "text": text,
            }
        )

    is_youtube_cache = ".youtube." in cache_path.name.lower()
    if is_youtube_cache:
        segments = _dedupe_rolling_captions(segments)
    duration = segments[-1]["end"] if segments else 0.0
    result: Dict = {"duration": duration, "segments": segments}
    if is_youtube_cache:
        result["provider"] = "YouTube Captions"
    words_path = _words_cache_path(cache_path)
    if words_path.is_file():
        try:
            payload = json.loads(words_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and payload.get("provider"):
                result["provider"] = str(payload["provider"])
            if isinstance(payload, dict) and isinstance(payload.get("reactions"), list) and payload["reactions"]:
                result["reactions"] = payload["reactions"]
            raw_words = payload.get("words") if isinstance(payload, dict) else payload
            if isinstance(raw_words, list) and raw_words:
                result["words"] = _normalize_word_items(raw_words)
        except Exception:
            pass
    return result


if os.name == "nt":
    _CUDA_RUNTIME_LIBS = ("cublas64_12.dll", "cudnn_ops64_9.dll")
else:
    _CUDA_RUNTIME_LIBS = ("libcublas.so.12", "libcudnn_ops.so.9")


# Handles from os.add_dll_directory; the directory leaves the search path once its handle is freed.
_DLL_DIR_HANDLES: List[object] = []


def _preload_pip_cuda_libs() -> None:
    """Load cuBLAS/cuDNN from the nvidia-*-cu12 wheels, if installed, so CTranslate2 finds them.

    The wheels put their libraries in site-packages, which the dynamic loader does not
    search; loading them by full path first makes CTranslate2's later lookup by name succeed.
    """
    import ctypes
    import glob

    for pkg in ("nvidia.cublas", "nvidia.cudnn"):
        try:
            module = __import__(pkg, fromlist=["__path__"])
        except ImportError:
            continue
        for base in list(getattr(module, "__path__", [])):
            libdir = os.path.join(base, "bin" if os.name == "nt" else "lib")
            if os.name == "nt" and os.path.isdir(libdir):
                # Lets each DLL find its siblings, which glob order may not have loaded yet.
                _DLL_DIR_HANDLES.append(os.add_dll_directory(libdir))
            pattern = "*.dll" if os.name == "nt" else "lib*.so*"
            for lib in sorted(glob.glob(os.path.join(libdir, pattern))):
                try:
                    ctypes.CDLL(lib, mode=getattr(ctypes, "RTLD_GLOBAL", 0))
                except OSError:
                    pass


def _cuda_usable() -> bool:
    """True when CTranslate2 sees a CUDA GPU and the cuBLAS/cuDNN libraries it needs can load."""
    import ctypes

    try:
        import ctranslate2  # type: ignore

        if ctranslate2.get_cuda_device_count() <= 0:
            return False
    except Exception:
        return False
    _preload_pip_cuda_libs()
    for name in _CUDA_RUNTIME_LIBS:
        try:
            ctypes.CDLL(name)
        except OSError:
            print(f"[transcribe/local] CUDA GPU found but {name} is missing, using CPU", flush=True)
            return False
    return True


def _resolve_device() -> str:
    configured = local_whisper_device()
    if configured == "cpu":
        return "cpu"
    if configured == "cuda":
        if not _cuda_usable():
            raise RuntimeError(
                "Local Whisper device is set to GPU (CUDA) only, but no usable NVIDIA GPU was found. "
                "Install the CUDA libraries inside Luna's .venv:\n"
                "    uv pip install --python .venv/bin/python nvidia-cublas-cu12 \"nvidia-cudnn-cu12==9.*\"\n"
                "or choose Auto or CPU only in Settings > AI Providers."
            )
        return "cuda"
    # faster-whisper runs on CTranslate2, so ask it rather than torch, which Luna does not install.
    return "cuda" if _cuda_usable() else "cpu"


_VTT_WORD_TS_RE = re.compile(r"<((?:\d{2}:)?\d{2}:\d{2}[\.,]\d{3})>")


def _extract_vtt_cue_words(text_raw: str, cue_start: float, cue_end: float) -> List[Dict]:
    """Extract per-word timestamps from YouTube VTT inline `<HH:MM:SS.mmm><c>` markup."""
    if not _VTT_WORD_TS_RE.search(text_raw):
        return []

    def _to_sec(ts_str: str) -> float:
        parts = ts_str.replace(",", ".").split(":")
        if len(parts) == 3:
            return float(parts[0]) * 3600.0 + float(parts[1]) * 60.0 + float(parts[2])
        return float(parts[0]) * 60.0 + float(parts[1])

    # Only inspect lines that actually carry inline karaoke timestamps (skip static scrolled top lines)
    timed_lines = [ln for ln in text_raw.splitlines() if _VTT_WORD_TS_RE.search(ln)]
    tokens: List[Tuple[float, str]] = []
    for line in timed_lines:
        stripped_tags = re.sub(r"</?c(?:\.[^>]*)?>", "", line)
        parts = _VTT_WORD_TS_RE.split(stripped_tags)
        cur_ts = cue_start
        for idx, part in enumerate(parts):
            if idx % 2 == 1:
                cur_ts = _to_sec(part)
                continue
            chunk = _clean_caption_text(part)
            if not chunk:
                continue
            for word in chunk.split():
                tokens.append((cur_ts, word))

    if not tokens:
        return []

    words: List[Dict] = []
    for idx, (ws, word) in enumerate(tokens):
        nxt_ts = tokens[idx + 1][0] if idx + 1 < len(tokens) else min(cue_end, ws + 0.55)
        we = max(ws + 0.06, min(cue_end, nxt_ts, ws + 0.85))
        words.append({"start": round(ws, 3), "end": round(we, 3), "text": word})
    return words


def _append_monotonic_word(words: List[Dict], text: str, ws: float, we: float, allow_repeat: bool = False) -> None:
    """Append word while enforcing monotonic boundaries and optionally dropping rolling duplicates."""
    token = _clean_caption_text(text)
    if not token:
        return
    ws = max(0.0, float(ws))
    we = max(ws + 0.06, float(we))
    if words and ws < words[-1]["start"] - 0.02:
        return
    if words and ws < words[-1]["start"] + 0.04:
        if not allow_repeat and token.lower() == words[-1]["text"].lower():
            return
        ws = round(words[-1]["start"] + 0.04, 3)
        we = max(we, round(ws + 0.04, 3))
    if words and ws < words[-1]["end"]:
        words[-1]["end"] = round(ws, 3)
    words.append({"start": round(ws, 3), "end": round(we, 3), "text": token})


def _parse_json3_content(content: str) -> Dict:
    """Parse YouTube json3 captions into non-overlapping segments plus exact word timings."""
    try:
        payload = json.loads(content)
    except (ValueError, TypeError):
        return {"duration": 0.0, "segments": []}
    events = payload.get("events") if isinstance(payload, dict) else None
    if not isinstance(events, list):
        return {"duration": 0.0, "segments": []}

    raw_segments: List[Dict] = []
    timed_words: List[Dict] = []
    reactions: List[Dict] = []

    # Precompute the next non-empty speech event start so word-level timing distribution
    # never stretches past the next event (which would cause _append_monotonic_word to drop it).
    ev_starts_valid: List[Tuple[int, float]] = []
    for i, e in enumerate(events):
        if not isinstance(e, dict) or e.get("aAppend"):
            continue
        e_segs = e.get("segs")
        if not isinstance(e_segs, list) or not e_segs:
            continue
        try:
            ts_s = max(0.0, float(e.get("tStartMs", 0)) / 1000.0)
        except (TypeError, ValueError):
            continue
        if any(isinstance(p, dict) and str(p.get("utf8") or "").strip() for p in e_segs):
            ev_starts_valid.append((i, ts_s))
    next_start_by_idx: Dict[int, float] = {}
    for pos, (i, ts_s) in enumerate(ev_starts_valid):
        for j in range(pos + 1, len(ev_starts_valid)):
            if ev_starts_valid[j][1] > ts_s + 0.05:
                next_start_by_idx[i] = ev_starts_valid[j][1]
                break

    for idx, ev in enumerate(events):
        if not isinstance(ev, dict):
            continue
        segs = ev.get("segs")
        if not isinstance(segs, list) or not segs:
            continue
        try:
            ev_start = max(0.0, float(ev.get("tStartMs", 0)) / 1000.0)
        except (TypeError, ValueError):
            continue
        dur_ms = ev.get("dDurationMs")
        if dur_ms is not None:
            try:
                ev_dur = max(0.05, float(dur_ms) / 1000.0)
            except (TypeError, ValueError):
                ev_dur = 2.0
        else:
            ev_dur = 2.0
        ev_end = ev_start + ev_dur

        nxt_ev_start = next_start_by_idx.get(idx)
        if dur_ms is None and nxt_ev_start is not None and nxt_ev_start > ev_start:
            ev_end = min(ev_end, nxt_ev_start)
        word_ev_end = min(ev_end, nxt_ev_start) if (nxt_ev_start is not None and nxt_ev_start > ev_start + 0.05) else ev_end

        seg_pieces: List[str] = []
        piece_entries: List[Tuple[float, List[str]]] = []
        for piece in segs:
            if not isinstance(piece, dict):
                continue
            raw_utf8 = str(piece.get("utf8") or "")
            try:
                t_off = max(0.0, float(piece.get("tOffsetMs", 0)) / 1000.0)
            except (TypeError, ValueError):
                t_off = 0.0
            tok_ts = ev_start + t_off
            for kind in _extract_reaction_tags(raw_utf8):
                reactions.append({"time": round(tok_ts, 2), "kind": kind})
            cleaned_piece = _clean_caption_text(raw_utf8)
            if not cleaned_piece:
                continue
            seg_pieces.append(cleaned_piece)
            toks = cleaned_piece.split()
            if toks:
                piece_entries.append((tok_ts, toks))

        # Distribute multi-word pieces proportionally within word_ev_end so
        # official/multi-word captions stay accurate without pushing past the next event.
        raw_tokens: List[Tuple[float, float, str, bool]] = []
        for p_idx, (p_start, p_words) in enumerate(piece_entries):
            p_end = piece_entries[p_idx + 1][0] if p_idx + 1 < len(piece_entries) else word_ev_end
            if p_end <= p_start + 0.04:
                p_end = max(p_start + 0.06 * len(p_words), word_ev_end)
            if len(p_words) == 1:
                raw_tokens.append((p_start, min(word_ev_end, max(p_start + 0.06, p_end)), p_words[0], False))
            else:
                avail = max(0.05 * len(p_words), p_end - p_start)
                if p_idx == len(piece_entries) - 1:
                    avail = min(avail, max(0.35 * len(p_words), len(p_words) * 0.65))
                if word_ev_end > p_start + 0.05:
                    avail = min(avail, word_ev_end - p_start)
                weights = [max(1, len(w)) for w in p_words]
                w_total = float(sum(weights) or 1)
                min_step = min(0.05, avail / max(1, len(p_words)))
                cursor = p_start
                for w_tok, wt in zip(p_words, weights):
                    w_dur = max(min_step, avail * (wt / w_total))
                    w_end = min(word_ev_end, cursor + w_dur) if word_ev_end > cursor + min_step else cursor + w_dur
                    raw_tokens.append((cursor, max(cursor + min_step, w_end), w_tok, True))
                    cursor = max(cursor + min_step, w_end)

        full_text = _clean_caption_text(" ".join(seg_pieces))
        if not full_text:
            continue

        # Trim 2-line rolling caption prefix overlap before extracting word tokens too
        if raw_segments and not ev.get("aAppend"):
            prev_words = raw_segments[-1]["text"].split()
            ev_words = [w for _, _, w, _ in raw_tokens]
            drop_k = 0
            max_k = min(len(prev_words), len(ev_words))
            for k in range(max_k, 1, -1):
                if prev_words[-k:] == ev_words[:k]:
                    overlap_chars = sum(len(w) for w in ev_words[:k]) + (k - 1)
                    if overlap_chars >= ROLLING_CAPTION_MIN_OVERLAP:
                        drop_k = k
                        break
            if drop_k > 0:
                raw_tokens = raw_tokens[drop_k:]

        if ev.get("aAppend") and raw_segments and raw_segments[-1]["end"] >= ev_start - 0.15:
            raw_segments[-1]["text"] = _clean_caption_text(raw_segments[-1]["text"] + " " + full_text)
            raw_segments[-1]["end"] = max(raw_segments[-1]["end"], round(ev_end, 3))
        else:
            raw_segments.append({"start": round(ev_start, 3), "end": round(ev_end, 3), "text": full_text})

        for w_idx, (ws, we_est, word, allow_rep) in enumerate(raw_tokens):
            nxt_ts = raw_tokens[w_idx + 1][0] if w_idx + 1 < len(raw_tokens) else min(word_ev_end, we_est)
            we = max(ws + 0.06, min(word_ev_end, max(we_est, nxt_ts), ws + 0.85))
            _append_monotonic_word(timed_words, word, ws, we, allow_repeat=allow_rep)

    segments = _dedupe_rolling_captions(raw_segments)
    if timed_words:
        # Rebuild segments directly from per-word timestamps at sentence boundaries and natural pauses
        # instead of preserving arbitrary 40-char YouTube screen display lines that chop mid-sentence.
        rebuilt = _words_to_segments(timed_words)
        if rebuilt:
            segments = _clamp_segment_overlaps(rebuilt)
        elif segments:
            segments = _clamp_segment_overlaps(_tighten_segments_with_words(segments, timed_words))
    duration = segments[-1]["end"] if segments else (timed_words[-1]["end"] if timed_words else 0.0)
    result: Dict = {"duration": duration, "segments": segments}
    if timed_words:
        result["words"] = timed_words
    if reactions:
        result["reactions"] = reactions
    return result


def _parse_vtt_content(content: str) -> Dict:
    """Parse WebVTT subtitle text into clean non-overlapping segments (plus inline words when present)."""
    segments = []
    vtt_words: List[Dict] = []
    reactions: List[Dict] = []
    ts_re = re.compile(r"((?:\d{1,2}:)?\d{2}:\d{2}[\.,]\d{3})\s*-->\s*((?:\d{1,2}:)?\d{2}:\d{2}[\.,]\d{3})")

    def to_sec(ts: str) -> float:
        ts = ts.replace(",", ".")
        parts = ts.split(":")
        if len(parts) == 3:
            return float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])
        return float(parts[0]) * 60 + float(parts[1])

    for block in re.split(r"\r?\n\s*\r?\n", content.replace("\ufeff", "")):
        lines = [ln for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        ts_idx = next((i for i, ln in enumerate(lines) if "-->" in ln), -1)
        if ts_idx < 0:
            continue
        m = ts_re.search(lines[ts_idx])
        if not m:
            continue
        cs = to_sec(m.group(1))
        ce = to_sec(m.group(2))
        text_raw = "\n".join(lines[ts_idx + 1 :])
        for kind in _extract_reaction_tags(text_raw):
            reactions.append({"time": round(cs, 2), "kind": kind})
        clean_text = _clean_caption_text(text_raw)
        if clean_text and ce > cs:
            segments.append({"start": cs, "end": ce, "text": clean_text})
            for w in _extract_vtt_cue_words(text_raw, cs, ce):
                _append_monotonic_word(vtt_words, w["text"], w["start"], w["end"])

    segments = _dedupe_rolling_captions(segments)
    if vtt_words:
        total_seg_words = sum(len(s["text"].split()) for s in segments)
        has_punct = any(is_sentence_ending_token(w["text"]) for w in vtt_words)
        rebuilt = (
            _words_to_segments(vtt_words)
            if (has_punct and total_seg_words > 0 and len(vtt_words) >= int(total_seg_words * 0.85))
            else []
        )
        if rebuilt:
            segments = _clamp_segment_overlaps(rebuilt)
        elif segments:
            segments = _clamp_segment_overlaps(_tighten_segments_with_words(segments, vtt_words))
    duration = segments[-1]["end"] if segments else 0.0
    result: Dict = {"duration": duration, "segments": segments}
    if vtt_words:
        result["words"] = vtt_words
    if reactions:
        result["reactions"] = reactions
    return result


def _normalize_lang_base(lang_code: Optional[str]) -> str:
    raw = str(lang_code or "").strip().lower()
    if not raw:
        return ""
    return raw.split("-")[0].split("_")[0]


def _select_best_subtitle_tracks(
    tracks_map: Optional[Dict[str, Dict[str, Dict[str, str]]]],
    *,
    explicit_lang: Optional[str] = None,
    video_lang: Optional[str] = None,
) -> List[Tuple[str, str, str]]:
    """Return prioritized [(lang_key, fmt, url)] preferring original video language over auto-translations."""
    if not isinstance(tracks_map, dict):
        return []
    manual = tracks_map.get("manual") if isinstance(tracks_map.get("manual"), dict) else {}
    auto = tracks_map.get("auto") if isinstance(tracks_map.get("auto"), dict) else {}
    if not manual and not auto:
        return []

    def _find_keys(pool: Dict[str, Dict[str, str]], target: str, *, orig_only: bool = False) -> List[str]:
        t_low = target.strip().lower()
        t_base = _normalize_lang_base(t_low)
        if not t_low:
            return []
        exact: List[str] = []
        regional: List[str] = []
        for k in pool.keys():
            kl = k.strip().lower()
            if orig_only:
                if kl in (f"{t_low}-orig", f"{t_base}-orig"):
                    exact.append(k)
                elif kl.endswith("-orig") and _normalize_lang_base(kl) == t_base:
                    regional.append(k)
            else:
                if kl == t_low or kl == t_base:
                    exact.append(k)
                elif _normalize_lang_base(kl) == t_base and not kl.endswith("-orig"):
                    regional.append(k)
        return exact + regional

    chosen_keys: List[Tuple[Dict[str, Dict[str, str]], str]] = []
    seen_pairs: set[Tuple[int, str]] = set()

    def _add(pool: Dict[str, Dict[str, str]], key: str) -> None:
        pair = (id(pool), key)
        if key in pool and pair not in seen_pairs:
            seen_pairs.add(pair)
            chosen_keys.append((pool, key))

    if explicit_lang:
        for k in _find_keys(manual, explicit_lang, orig_only=False):
            _add(manual, k)
        for k in _find_keys(auto, explicit_lang, orig_only=True):
            _add(auto, k)
        for k in _find_keys(auto, explicit_lang, orig_only=False):
            _add(auto, k)
    else:
        v_lang = str(video_lang or "").strip()
        if v_lang:
            # Prefer manual captions in original language, then native auto-captions (*-orig), then base auto.
            for k in _find_keys(manual, v_lang, orig_only=False):
                _add(manual, k)
            for k in _find_keys(auto, v_lang, orig_only=True):
                _add(auto, k)
            for k in _find_keys(auto, v_lang, orig_only=False):
                _add(auto, k)

        # Any explicit '-orig' track in auto captions represents the original spoken track (never auto-translated).
        for k in sorted(auto.keys()):
            if k.strip().lower().endswith("-orig"):
                _add(auto, k)

        # Next prefer manual captions in common languages before arbitrary auto-translated tracks.
        for fallback_l in ("en", "id"):
            for k in _find_keys(manual, fallback_l, orig_only=False):
                _add(manual, k)
        for k in sorted(manual.keys()):
            _add(manual, k)
        for fallback_l in ("en", "id"):
            for k in _find_keys(auto, fallback_l, orig_only=False):
                _add(auto, k)

    candidates: List[Tuple[str, str, str]] = []
    seen_urls: set[str] = set()
    for pool, key in chosen_keys:
        fmt_map = pool.get(key) or {}
        for fmt in ("json3", "vtt"):
            url = str(fmt_map.get(fmt) or "").strip()
            if url and url not in seen_urls:
                seen_urls.add(url)
                candidates.append((key, fmt, url))
    return candidates


def _get_through_proxy(url: str, headers: Dict[str, str], timeout: float) -> str:
    """GET through LUNA_PROXY. urllib has no SOCKS support, so this uses requests."""
    import requests

    resp = requests.get(url, headers=headers, timeout=timeout, proxies=requests_proxies())
    if resp.status_code >= 400:
        raise urllib.error.HTTPError(url, resp.status_code, resp.reason, resp.headers, None)
    return resp.content.decode("utf-8", errors="ignore")


def _fetch_subtitle_url_with_backoff(
    url: str,
    *,
    fmt: str,
    timeout: float = 15.0,
    max_retries: int = 2,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Optional[Dict]:
    """Download a signed YouTube json3/vtt subtitle URL directly with 429/5xx jitter backoff."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9",
    }
    for attempt in range(max_retries + 1):
        try:
            if network_proxy():
                raw = _get_through_proxy(url, headers, timeout)
            else:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="ignore")
            if not raw.strip():
                return None
            parsed = _parse_json3_content(raw) if fmt == "json3" else _parse_vtt_content(raw)
            if parsed and parsed.get("segments"):
                return parsed
            return None
        except urllib.error.HTTPError as e:
            retryable = e.code in (429, 500, 502, 503, 504)
            if retryable and attempt < max_retries:
                delay = (1.2 * (2 ** attempt)) + random.uniform(0.2, 0.7)
                print(
                    f"[transcribe/subtitles] HTTP {e.code} on {fmt} fetch, backing off {delay:.2f}s (attempt {attempt + 1}/{max_retries})...",
                    flush=True,
                )
                sleep_fn(delay)
                continue
            print(f"[transcribe/subtitles] Direct {fmt} HTTP error ({e.code}): {e}", flush=True)
            return None
        except Exception as e:
            if attempt < max_retries:
                delay = (1.0 * (2 ** attempt)) + random.uniform(0.2, 0.6)
                print(
                    f"[transcribe/subtitles] Direct {fmt} fetch error ({e}), retrying in {delay:.2f}s...",
                    flush=True,
                )
                sleep_fn(delay)
                continue
            print(f"[transcribe/subtitles] Direct {fmt} fetch failed: {e}", flush=True)
            return None
    return None


def _try_fetch_native_youtube_subtitles(
    video_url: Optional[str],
    media_path: str,
    language: Optional[str] = None,
) -> Optional[Dict]:
    """Check and extract native original-language YouTube captions cleanly without auto-translate mixups."""
    from .downloader import (
        _extract_youtube_video_id,
        _save_download_info_sidecar,
        get_last_download_info,
        probe_youtube_metadata,
        shared_video_cache_dir,
    )

    vid = _extract_youtube_video_id(video_url or media_path)
    dl_info = get_last_download_info()
    info_matches_vid = bool(vid and dl_info and str(dl_info.get("id") or "") == vid)
    if (
        vid
        and not info_matches_vid
        and media_path
        and os.path.isfile(media_path)
        and video_url
        and str(video_url).startswith(("http://", "https://"))
    ):
        try:
            probed = probe_youtube_metadata(video_url)
            if probed and str(probed.get("id") or "") == vid:
                dl_info = probed
                info_matches_vid = True
                _save_download_info_sidecar(shared_video_cache_dir(), probed)
        except Exception:
            pass
    video_lang = str(dl_info.get("language") or "").strip() if info_matches_vid else ""
    video_lang_base = _normalize_lang_base(video_lang)
    subtitle_tracks = dl_info.get("subtitle_tracks") if info_matches_vid else None

    # 1. Check if yt-dlp already extracted any subtitle file (.json3, .vtt, or .srt) alongside media_path
    if media_path:
        stem = Path(media_path).stem
        parent_dir = Path(media_path).parent
        if language:
            langs_pref = [language.lower(), f"{_normalize_lang_base(language)}-orig"]
        elif video_lang_base:
            langs_pref = list(dict.fromkeys([f"{video_lang_base}-orig", video_lang.lower(), video_lang_base, "en-orig", "id-orig", "en", "id"]))
        else:
            langs_pref = ["en-orig", "id-orig", "en", "id"]

        def _sort_by_lang(path_obj: Path) -> int:
            fn = path_obj.name.lower()
            for idx, l in enumerate(langs_pref):
                if f".{l}." in fn or f"-{l}." in fn:
                    return idx
            if "-orig." in fn:
                return len(langs_pref)
            return 999

        def _is_ytdlp_sidecar(path_obj: Path) -> bool:
            low = path_obj.name.lower()
            # Exclude Luna's own STT cache files (*.groq.*, *.whisper.*, *.gemini.*, *.elevenlabs.*)
            if any(tok in low for tok in (".groq.", ".whisper.", ".gemini.", ".elevenlabs.", ".youtube.")):
                return False
            # If video_lang is known, ignore stale sidecars from a mismatched translated language.
            if video_lang_base and not language:
                parts = low.split(".")
                if len(parts) >= 3:
                    lang_part = parts[-2]
                    if _normalize_lang_base(lang_part) != video_lang_base:
                        return False
            return True

        if parent_dir.exists():
            json3_candidates = sorted(
                (p for p in parent_dir.glob(f"{stem}.*.json3") if _is_ytdlp_sidecar(p)),
                key=_sort_by_lang,
            )
            for sub_file in json3_candidates:
                try:
                    with open(sub_file, "r", encoding="utf-8", errors="ignore") as f:
                        parsed = _parse_json3_content(f.read())
                    if parsed and parsed.get("segments"):
                        print(f"[transcribe/subtitles] Reused yt-dlp json3 subtitle: {sub_file.name}", flush=True)
                        return parsed
                except Exception as e:
                    print(f"[transcribe/subtitles] json3 parse notice: {e}", flush=True)

            vtt_candidates = sorted(
                (p for p in parent_dir.glob(f"{stem}.*.vtt") if _is_ytdlp_sidecar(p)),
                key=_sort_by_lang,
            )
            for sub_file in vtt_candidates:
                try:
                    with open(sub_file, "r", encoding="utf-8", errors="ignore") as f:
                        parsed = _parse_vtt_content(f.read())
                    if parsed and parsed.get("segments"):
                        print(f"[transcribe/subtitles] Reused yt-dlp extracted VTT subtitle: {sub_file.name}", flush=True)
                        return parsed
                except Exception as e:
                    print(f"[transcribe/subtitles] VTT parse notice: {e}", flush=True)

            srt_candidates = sorted(
                (p for p in parent_dir.glob(f"{stem}.*.srt") if _is_ytdlp_sidecar(p)),
                key=_sort_by_lang,
            )
            for sub_file in srt_candidates:
                try:
                    parsed = _load_srt_cache(sub_file)
                    if parsed and parsed.get("segments"):
                        print(f"[transcribe/subtitles] Reused yt-dlp extracted SRT subtitle: {sub_file.name}", flush=True)
                        return parsed
                except Exception as e:
                    print(f"[transcribe/subtitles] SRT parse notice: {e}", flush=True)

    # 2. Fast path: reuse signed json3/vtt subtitle URL directly from extract_info metadata (zero redundant yt-dlp call)
    if subtitle_tracks:
        track_candidates = _select_best_subtitle_tracks(
            subtitle_tracks,
            explicit_lang=language,
            video_lang=video_lang,
        )
        for lang_key, fmt, track_url in track_candidates[:4]:
            parsed = _fetch_subtitle_url_with_backoff(track_url, fmt=fmt, timeout=15.0, max_retries=2)
            if parsed and parsed.get("segments"):
                print(
                    f"[transcribe/subtitles] Fetched {fmt} directly from extract_info "
                    f"(lang={lang_key}, video_lang={video_lang or 'unknown'}, "
                    f"{len(parsed['segments'])} segments, {len(parsed.get('words') or [])} words)",
                    flush=True,
                )
                return parsed

    # 3. Query YouTubeTranscriptApi directly, respecting original spoken language first
    api_result: Optional[Dict] = None
    api_track_generated = False
    target_t = None
    if vid:
        try:
            from youtube_transcript_api import YouTubeTranscriptApi
            api = YouTubeTranscriptApi(**caption_api_options())
            t_list = api.list(vid)
            all_tracks = list(t_list)

            if language:
                langs = [language, f"{_normalize_lang_base(language)}-orig", _normalize_lang_base(language)]
            elif video_lang_base:
                langs = list(dict.fromkeys([video_lang, video_lang_base, f"{video_lang_base}-orig"]))
            else:
                langs = []

            for l in langs:
                if not l:
                    continue
                try:
                    target_t = t_list.find_transcript([l])
                    if target_t:
                        break
                except Exception:
                    pass

            if not target_t and all_tracks:
                if language:
                    target_base = _normalize_lang_base(language)
                    target_t = next(
                        (tr for tr in all_tracks if _normalize_lang_base(getattr(tr, "language_code", "")) == target_base),
                        None,
                    )
                elif video_lang_base:
                    target_t = next(
                        (
                            tr for tr in all_tracks
                            if _normalize_lang_base(getattr(tr, "language_code", "")) == video_lang_base
                            and not getattr(tr, "is_generated", True)
                        ),
                        None,
                    ) or next(
                        (tr for tr in all_tracks if _normalize_lang_base(getattr(tr, "language_code", "")) == video_lang_base),
                        None,
                    )
                if not target_t:
                    # Prefer non-generated (manual) original tracks before auto-generated fallback.
                    target_t = (
                        next((tr for tr in all_tracks if not getattr(tr, "is_generated", True)), None)
                        or next((tr for tr in all_tracks if _normalize_lang_base(getattr(tr, "language_code", "")) in ("en", "id")), None)
                        or all_tracks[0]
                    )

            if target_t:
                api_track_generated = bool(getattr(target_t, "is_generated", True))
                data = target_t.fetch()
                raw_segments = []
                for entry in data:
                    start = float(entry["start"] if isinstance(entry, dict) else getattr(entry, "start", 0.0))
                    dur = float((entry.get("duration", 2.0) if isinstance(entry, dict) else getattr(entry, "duration", 2.0)) or 2.0)
                    text = _clean_caption_text(str(entry.get("text", "") if isinstance(entry, dict) else getattr(entry, "text", "")))
                    if text:
                        raw_segments.append({"start": start, "end": round(start + dur, 3), "text": text})
                segments = _dedupe_rolling_captions(raw_segments)
                if segments:
                    duration = segments[-1]["end"]
                    api_result = {"duration": duration, "segments": segments}
                    if not api_track_generated:
                        print(f"[transcribe/youtube-api] Instant native captions fetched ({len(segments)} segments, {duration:.0f}s) in < 0.5s!", flush=True)
                        return api_result
        except Exception as e:
            print(f"[transcribe/youtube-api] YouTube native transcript note: {e}", flush=True)

        # 4. Fallback: extract json3/VTT via yt-dlp with original-language preference & retry backoff
        try:
            from .downloader import _import_ytdlp
            yt_dlp = _import_ytdlp()
            target_url = video_url if (video_url and video_url.startswith("http")) else f"https://www.youtube.com/watch?v={vid}"

            if media_path and Path(media_path).parent.exists():
                out_dir = Path(media_path).parent
                out_stem = Path(media_path).stem
            else:
                out_dir = Path("output")
                out_dir.mkdir(parents=True, exist_ok=True)
                out_stem = f"source_{vid}"

            sub_template = str(out_dir / f"{out_stem}.%(ext)s")
            detected_orig_lang = video_lang
            if not detected_orig_lang and not language and target_t is not None:
                detected_orig_lang = str(getattr(target_t, "language_code", "") or "").strip()

            if language:
                base_l = _normalize_lang_base(language)
                sub_langs = list(dict.fromkeys([language, f"{base_l}-orig", base_l]))
            elif detected_orig_lang:
                base_l = _normalize_lang_base(detected_orig_lang)
                sub_langs = list(dict.fromkeys([f"{base_l}-orig", detected_orig_lang, base_l]))
            else:
                # Match any original spoken auto-caption (*-orig) first so foreign videos never pull machine-translated ID.
                sub_langs = [".*-orig", "en-orig", "id-orig", "en", "id"]

            cookie_file = youtube_cookie_file(os.path.join(ROOT_DIR, "cookies.txt"))
            for sub_attempt, fmt_pref in enumerate(("json3/vtt", "vtt")):
                ydl_sub_opts = {
                    "skip_download": True,
                    "writesubtitles": True,
                    "writeautomaticsub": True,
                    "subtitleslangs": sub_langs,
                    "subtitlesformat": fmt_pref,
                    "outtmpl": sub_template,
                    "socket_timeout": 15,
                    "retries": 2,
                    "sleep_subtitles": 1,
                    "quiet": True,
                    "no_warnings": True,
                    "ignoreerrors": True,
                }
                if cookie_file:
                    ydl_sub_opts["cookiefile"] = cookie_file
                if network_proxy():
                    ydl_sub_opts["proxy"] = network_proxy()

                print(
                    f"[transcribe/yt-dlp-subs] Fetching YouTube {fmt_pref} subtitles for {vid} "
                    f"(langs={sub_langs}, attempt {sub_attempt + 1}/2)...",
                    flush=True,
                )
                try:
                    with yt_dlp.YoutubeDL(ydl_sub_opts) as ydl:
                        ydl.download([target_url])
                except Exception as dl_exc:
                    print(f"[transcribe/yt-dlp-subs] attempt {sub_attempt + 1} notice: {dl_exc}", flush=True)

                def _lang_rank(p: Path) -> Tuple[int, str]:
                    low = p.name.lower()
                    if language and (
                        f".{language.lower()}." in low
                        or f".{_normalize_lang_base(language)}-orig." in low
                        or f".{language.lower()}-orig." in low
                    ):
                        return (0, low)
                    if detected_orig_lang:
                        base_det = _normalize_lang_base(detected_orig_lang)
                        if f".{base_det}-orig." in low or f".{detected_orig_lang.lower()}-orig." in low:
                            return (1, low)
                        if f".{detected_orig_lang.lower()}." in low or f".{base_det}." in low:
                            return (2, low)
                    if ".en-orig." in low or re.search(r"\.en-[a-z]{2}-orig\.", low):
                        return (3, low)
                    if ".id-orig." in low or re.search(r"\.id-[a-z]{2}-orig\.", low):
                        return (4, low)
                    if "-orig." in low:
                        return (5, low)
                    if ".en." in low or ".id." in low:
                        return (6, low)
                    return (7, low)

                json3_matches = sorted(out_dir.glob(f"{out_stem}*.json3"), key=_lang_rank)
                for sub_file in json3_matches:
                    try:
                        with open(sub_file, "r", encoding="utf-8", errors="ignore") as f:
                            parsed = _parse_json3_content(f.read())
                        if parsed and parsed.get("segments"):
                            if not api_result or parsed.get("words"):
                                print(
                                    f"[transcribe/subtitles] Extracted yt-dlp json3 subtitle: {sub_file.name} "
                                    f"({len(parsed['segments'])} segments, {len(parsed.get('words') or [])} words)",
                                    flush=True,
                                )
                                return parsed
                    except Exception as e:
                        print(f"[transcribe/subtitles] json3 parse notice: {e}", flush=True)

                vtt_matches = sorted(out_dir.glob(f"{out_stem}*.vtt"), key=_lang_rank)
                for sub_file in vtt_matches:
                    try:
                        with open(sub_file, "r", encoding="utf-8", errors="ignore") as f:
                            parsed = _parse_vtt_content(f.read())
                        if parsed and parsed.get("segments"):
                            if not api_result or parsed.get("words"):
                                print(
                                    f"[transcribe/subtitles] Extracted yt-dlp VTT subtitle: {sub_file.name} "
                                    f"({len(parsed['segments'])} segments, {len(parsed.get('words') or [])} words)",
                                    flush=True,
                                )
                                return parsed
                    except Exception as e:
                        print(f"[transcribe/subtitles] VTT parse notice: {e}", flush=True)

                if sub_attempt == 0:
                    time.sleep(1.5 + random.uniform(0.2, 0.8))
        except Exception as e:
            print(f"[transcribe/yt-dlp-subs] yt-dlp subtitle extraction notice: {e}", flush=True)

    if api_result:
        print(
            f"[transcribe/youtube-api] Using deduplicated YouTube captions "
            f"({len(api_result['segments'])} segments, {api_result['duration']:.0f}s)",
            flush=True,
        )
        return api_result

    return None


def fetch_native_transcript_only(
    video_url: str,
    out_dir: Optional[str] = None,
    language: Optional[str] = None,
    on_status: Optional[Callable[[str], None]] = None,
) -> Optional[Dict]:
    """Fetch YouTube json3/VTT/TranscriptAPI captions before any full video download."""
    from .downloader import _extract_youtube_video_id

    vid = _extract_youtube_video_id(video_url)
    if not vid:
        return None
    if on_status:
        on_status("checking_transcript")
    cache_anchor = str(Path(out_dir or local_output_dir()) / f"source_{vid}.json3")
    native = _try_fetch_native_youtube_subtitles(video_url, cache_anchor, language=language)
    if native and native.get("segments"):
        native["provider"] = "YouTube json3 Captions" if native.get("words") else "YouTube Subtitle Scraper"
        if on_status:
            on_status("transcript_found")
        return native
    return None


def transcribe_local(
    media_path: str,
    video_url: Optional[str] = None,
    language: Optional[str] = None,
    on_status: Optional[Callable[[str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Dict:
    """Return a transcript for media_path.

    Sequence:
      1. Reuses cached transcript if valid.
      2. Checks YouTube native captions (YouTubeTranscriptApi / yt-dlp subtitles) in 0.5s.
      3. If no native captions, uses the configured STT provider (or resolves 'auto' fallback).
    """
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("CANCELLED_BY_USER")

    # Check cache for configured provider AND separate YouTube caption cache
    provider = transcribe_provider()
    cache_provider = "youtube" if provider == "youtube" else provider
    cache_candidates = [_transcript_cache_path(media_path, cache_provider, language)]
    if provider == "auto":
        cache_candidates.insert(0, _transcript_cache_path(media_path, "youtube", language))

    for cache_path in cache_candidates:
        if not cache_path.exists():
            continue
        source_mtime = os.path.getmtime(media_path)
        cache_mtime = cache_path.stat().st_mtime
        if cache_mtime >= source_mtime:
            print(f"[transcribe/local] reusing cached transcript: {cache_path}", flush=True)
            try:
                cached = _load_srt_cache(cache_path)
            except (OSError, ValueError) as e:
                print(f"[transcribe/local] cached transcript is invalid ({e}), deleting: {cache_path}", flush=True)
                cache_path.unlink(missing_ok=True)
                cached = None
            if cached is not None:
                if not cached["segments"] or cached["duration"] <= 0.0:
                    print(f"[transcribe/local] cache is empty/invalid, deleting: {cache_path}", flush=True)
                    cache_path.unlink(missing_ok=True)
                else:
                    print(
                        f"[transcribe/local] {len(cached['segments'])} cached segments, "
                        f"{cached['duration']:.0f}s of audio",
                        flush=True,
                    )
                    if on_status:
                        on_status("transcript_found")
                    return cached

    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("CANCELLED_BY_USER")

    # Step 1: Check YouTube native transcript (fast & free)
    if on_status:
        on_status("checking_transcript")

    native_transcript = _try_fetch_native_youtube_subtitles(video_url, media_path, language=language)
    if native_transcript and native_transcript.get("segments"):
        native_transcript["provider"] = (
            "YouTube json3 Captions" if native_transcript.get("words") else "YouTube Captions"
        )
        if on_status:
            on_status("transcript_found")
        _write_srt_cache(media_path, native_transcript, "youtube", language)
        return native_transcript

    if provider == "youtube":
        from .config import free_fast_mode as _is_free_fast
        if _is_free_fast():
            raise RuntimeError(
                "No YouTube captions found for this video. Turn off Free & Fast Mode or switch "
                "Transcription provider in Settings to transcribe audio."
            )
        raise RuntimeError(
            "No YouTube captions found for this video. Switch Transcription provider in Settings "
            "to Auto (YouTube Captions First), Local Whisper, or a cloud speech-to-text provider."
        )

    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("CANCELLED_BY_USER")

    # Step 2: Native not found, resolve fallback STT engine
    effective_stt = _resolve_auto_stt() if provider == "auto" else provider
    if provider == "auto" and effective_stt == "whisper" and not _whisper_installed():
        raise RuntimeError(speech_to_text_unavailable_reason() or "faster-whisper is not installed.")

    cancel_kw = {"cancel_event": cancel_event} if cancel_event is not None else {}

    if effective_stt == "groq":
        if on_status:
            on_status("transcribing_groq")
        transcript = _transcribe_local_groq(media_path, language=language, on_status=on_status, **cancel_kw)
        transcript["provider"] = "Groq Cloud Whisper"
    elif effective_stt == "gemini":
        if on_status:
            on_status("transcribing_gemini")
        transcript = _transcribe_local_gemini(media_path, language=language, on_status=on_status, **cancel_kw)
        transcript["provider"] = "Gemini AI"
    elif effective_stt == "elevenlabs":
        if on_status:
            on_status("transcribing_elevenlabs")
        transcript = _transcribe_local_elevenlabs(media_path, language=language, on_status=on_status, **cancel_kw)
        transcript["provider"] = "ElevenLabs Scribe"
    elif effective_stt == "whisper":
        if on_status:
            on_status("transcribing_local")
        transcript = _transcribe_local_whisper(media_path, language=language, **cancel_kw)
        transcript["provider"] = "Faster-Whisper Local"
    else:
        raise RuntimeError(
            f"Unknown LOCAL_TRANSCRIBE_PROVIDER={provider!r}. "
            "Use 'auto', 'youtube', 'groq', 'gemini', 'elevenlabs', or 'whisper'."
        )

    cache_path = _write_srt_cache(media_path, transcript, effective_stt, language)
    print(f"[transcribe/local] wrote cache: {cache_path} (provider: {transcript.get('provider')})", flush=True)
    return transcript


GROQ_FREE_TIER_MAX_BYTES = 25 * 1024 * 1024  # 25MB, Groq free-tier upload limit


def _extract_compressed_audio(media_path: str, out_path: str) -> None:
    """Extract audio-only, mono 16kHz Opus at a low bitrate.

    This is what keeps the upload small enough for Groq's free-tier 25MB
    limit — sending the raw video (or even raw-quality audio) blows past it
    on anything longer than a few minutes. Speech recognition doesn't need
    music-quality audio, so a low bitrate here costs nothing in practice.
    """
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-i", media_path,
        "-vn",  # no video
        "-ac", "1",  # mono
        "-ar", "16000",  # 16kHz
        "-c:a", "libopus", "-b:a", "24k",
        out_path,
    ]
    _run_ffmpeg(cmd)


GROQ_CHUNK_SECONDS = 1200  # 20 minutes at 24kbps opus is ~3.6 MB, well under Groq's 25 MB limit


def _split_ogg_chunks(audio_path: str, tmp_dir: str, chunk_seconds: int = GROQ_CHUNK_SECONDS) -> List[Tuple[str, float]]:
    """Split oversized compressed audio into smaller Opus chunks with start offsets."""
    try:
        duration = _probe_media_duration(audio_path)
    except Exception:
        return []
    if duration <= chunk_seconds:
        return [(audio_path, 0.0)]
    chunks: List[Tuple[str, float]] = []
    offset = 0.0
    index = 0
    while offset < duration:
        chunk_path = os.path.join(tmp_dir, f"groq_chunk_{index:03d}.ogg")
        try:
            _run_ffmpeg([
                "ffmpeg", "-y", "-loglevel", "error",
                "-ss", f"{offset:.3f}",
                "-i", audio_path,
                "-t", f"{chunk_seconds:.3f}",
                "-vn", "-ac", "1", "-ar", "16000",
                "-c:a", "libopus", "-b:a", "24k",
                chunk_path,
            ])
        except RuntimeError:
            return []
        if not os.path.exists(chunk_path) or os.path.getsize(chunk_path) == 0:
            return []
        chunks.append((chunk_path, offset))
        offset += chunk_seconds
        index += 1
    return chunks


def _transcribe_local_groq(
    media_path: str,
    language: Optional[str] = None,
    on_status: Optional[Callable[[str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Dict:
    """Transcribe via Groq's hosted Whisper Large v3 Turbo (fast, needs GROQ_API_KEY).

    on_status, if given, is called with short human-readable status strings
    ("extracting_audio", "uploading") so the caller (e.g. the web app)
    can show progress without this module knowing anything about the caller UI.
    """
    from openai import OpenAI

    from .config import groq_base_url, groq_whisper_model, require_groq_key

    # Validate Groq API key upfront before spending time extracting audio
    groq_api_key = require_groq_key()
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("CANCELLED_BY_USER")
    if on_status:
        on_status("extracting_audio")

    groq_model_name = groq_whisper_model()
    segments: List[Dict] = []
    words: List[Dict] = []
    total_duration = 0.0

    with tempfile.TemporaryDirectory() as tmpdir:
        audio_path = os.path.join(tmpdir, "audio.ogg")
        _extract_compressed_audio(media_path, audio_path)

        audio_size = os.path.getsize(audio_path)
        print(f"[transcribe/local] extracted audio: {audio_size / 1024 / 1024:.1f} MB", flush=True)

        chunks: List[Tuple[str, float]]
        if audio_size > GROQ_FREE_TIER_MAX_BYTES:
            chunks = _split_ogg_chunks(audio_path, tmpdir)
            if not chunks or any(os.path.getsize(p) > GROQ_FREE_TIER_MAX_BYTES for p, _ in chunks):
                raise RuntimeError(
                    f"Extracted audio ({audio_size / 1024 / 1024:.1f} MB) exceeds "
                    f"the Groq upload limit (25 MB). Switch Transcription provider in Settings "
                    f"to Auto (YouTube Captions First) or Local Whisper for very long videos."
                )
            print(f"[transcribe/local] split long audio into {len(chunks)} Groq chunks", flush=True)
        else:
            chunks = [(audio_path, 0.0)]

        if on_status:
            on_status("uploading")

        print(f"[transcribe/local] groq model={groq_model_name}", flush=True)
        client = OpenAI(api_key=groq_api_key, base_url=groq_base_url())

        for chunk_path, offset in chunks:
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("CANCELLED_BY_USER")
            try:
                with open(chunk_path, "rb") as f:
                    response = client.audio.transcriptions.create(
                        file=f,
                        model=groq_model_name,
                        language=language,
                        response_format="verbose_json",
                        timestamp_granularities=["word", "segment"],
                    )
            except Exception as err:
                if "timestamp_granularities" not in str(err).lower():
                    raise
                with open(chunk_path, "rb") as f:
                    response = client.audio.transcriptions.create(
                        file=f,
                        model=groq_model_name,
                        language=language,
                        response_format="verbose_json",
                        timestamp_granularities=["segment"],
                    )

            raw_segments = getattr(response, "segments", None) or []
            raw_words = getattr(response, "words", None) or []
            chunk_words = _normalize_word_items(raw_words)
            if offset > 0.0:
                chunk_words = [
                    {
                        "start": round(w["start"] + offset, 3),
                        "end": round(w["end"] + offset, 3),
                        "text": w["text"],
                    }
                    for w in chunk_words
                ]
            chunk_segs = [
                {
                    "start": round(float(s["start"] if isinstance(s, dict) else s.start) + offset, 3),
                    "end": round(float(s["end"] if isinstance(s, dict) else s.end) + offset, 3),
                    "text": str(s["text"] if isinstance(s, dict) else s.text).strip(),
                }
                for s in raw_segments
                if str(s["text"] if isinstance(s, dict) else s.text).strip()
            ]
            if chunk_segs and chunk_words:
                chunk_segs = _tighten_segments_with_words(chunk_segs, chunk_words)
            elif not chunk_segs and chunk_words:
                chunk_segs = _words_to_segments(chunk_words)
            segments.extend(chunk_segs)
            words.extend(chunk_words)
            chunk_dur = float(getattr(response, "duration", 0.0) or 0.0)
            total_duration = max(total_duration, offset + chunk_dur)

    duration = total_duration or (
        segments[-1]["end"] if segments else (words[-1]["end"] if words else 0.0)
    )
    print(
        f"[transcribe/local] {len(segments)} segments, {len(words)} words, {duration:.0f}s of audio (groq)",
        flush=True,
    )
    result: Dict = {"duration": duration, "segments": segments}
    if words:
        result["words"] = words
    return result


# Scribe returns words, not segments. These caps keep a segment close to what the
# Whisper providers return, so clip ranking sees sentence-sized lines.
ELEVENLABS_SEGMENT_PAUSE_SECONDS = 0.8
ELEVENLABS_SEGMENT_MAX_SECONDS = 12.0
ELEVENLABS_SEGMENT_MAX_CHARS = 220
_SENTENCE_ENDINGS = (".", "?", "!", "…", "。", "？", "！")


def _elevenlabs_words_to_segments(words: List[Dict]) -> List[Dict]:
    """Group Scribe word timestamps into segments.

    A segment closes at sentence punctuation, at a pause between words, before the next
    word would push it past the time cap, or once it reaches the length cap. Audio events
    such as "(laughter)" are dropped.
    """
    segments: List[Dict] = []
    parts: List[str] = []
    start: Optional[float] = None
    end: Optional[float] = None

    def flush() -> None:
        nonlocal parts, start, end
        text = "".join(parts).strip()
        if text and start is not None and end is not None:
            segments.append({"start": start, "end": end, "text": text})
        parts, start, end = [], None, None

    for item in words:
        if not isinstance(item, dict):
            continue
        kind = item.get("type") or "word"
        text = str(item.get("text") or "")
        if kind == "spacing":
            if parts:
                parts.append(text)
            continue
        if kind != "word" or not text.strip():
            continue
        word_start = float(item.get("start") or 0.0)
        word_end = float(item.get("end") or word_start)
        if start is not None and end is not None and (
            word_start - end >= ELEVENLABS_SEGMENT_PAUSE_SECONDS
            or word_end - start > ELEVENLABS_SEGMENT_MAX_SECONDS
        ):
            flush()
        if start is None:
            start = word_start
        end = word_end if end is None else max(end, word_end)
        parts.append(text)
        if text.rstrip().endswith(_SENTENCE_ENDINGS) or len("".join(parts)) >= ELEVENLABS_SEGMENT_MAX_CHARS:
            flush()
    flush()
    return segments


def _elevenlabs_error_detail(response) -> str:
    """Return the readable part of an ElevenLabs error body, never the request itself."""
    try:
        body = response.json()
    except ValueError:
        return (response.text or "").strip()[:200]
    detail = body.get("detail") if isinstance(body, dict) else body
    if isinstance(detail, dict):
        detail = detail.get("message") or detail.get("status") or detail
    return str(detail)[:200]


def _transcribe_local_elevenlabs(
    media_path: str,
    language: Optional[str] = None,
    on_status: Optional[Callable[[str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Dict:
    """Transcribe via ElevenLabs Scribe speech-to-text (needs ELEVENLABS_API_KEY)."""
    import requests

    from .config import elevenlabs_base_url, elevenlabs_stt_model, require_elevenlabs_key

    api_key = require_elevenlabs_key()
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("CANCELLED_BY_USER")
    model_id = elevenlabs_stt_model()

    if on_status:
        on_status("extracting_audio")

    with tempfile.TemporaryDirectory() as tmpdir:
        audio_path = os.path.join(tmpdir, "audio.ogg")
        _extract_compressed_audio(media_path, audio_path)
        audio_size = os.path.getsize(audio_path)
        print(f"[transcribe/local] extracted audio: {audio_size / 1024 / 1024:.1f} MB", flush=True)

        if on_status:
            on_status("uploading")

        form = {"model_id": model_id, "timestamps_granularity": "word", "tag_audio_events": "false"}
        if language:
            form["language_code"] = language
        print(f"[transcribe/local] elevenlabs model={model_id}", flush=True)
        with open(audio_path, "rb") as f:
            response = requests.post(
                f"{elevenlabs_base_url()}/v1/speech-to-text",
                headers={"xi-api-key": api_key},
                data=form,
                files={"file": ("audio.ogg", f, "audio/ogg")},
                timeout=(30, 900),
            )

    if response.status_code != 200:
        raise RuntimeError(
            f"ElevenLabs transcription failed ({response.status_code}): {_elevenlabs_error_detail(response)}"
        )

    raw_words = response.json().get("words") or []
    segments = _elevenlabs_words_to_segments(raw_words)
    clean_words = _normalize_word_items(raw_words)
    try:
        duration = _probe_media_duration(media_path)
    except (OSError, RuntimeError, ValueError):
        duration = 0.0
    duration = duration or (segments[-1]["end"] if segments else 0.0)
    print(f"[transcribe/local] {len(segments)} segments, {len(clean_words)} words, {duration:.0f}s of audio (elevenlabs)", flush=True)
    result: Dict = {"duration": duration, "segments": segments}
    if clean_words:
        result["words"] = clean_words
    return result



# Whisper decodes its whole input into memory, and its features scale with length: a
# four-hour file needs over 10 GB of RAM. Ten-minute windows keep memory flat.
WHISPER_CHUNK_SECONDS = 600

# Job errors are cut at 240 characters, so the hint names only this OS's interpreter path.
_VENV_PYTHON = ".venv\\Scripts\\python.exe" if os.name == "nt" else ".venv/bin/python"
WHISPER_INSTALL_HINT = (
    f"To use local Whisper, run: uv pip install --python {_VENV_PYTHON} "
    "-r requirements-whisper.txt, then restart Luna."
)


def _whisper_installed() -> bool:
    import importlib.util

    return importlib.util.find_spec("faster_whisper") is not None


def _resolve_auto_stt() -> str:
    """The provider Auto falls back to when a video has no YouTube captions."""
    if os.getenv("GROQ_API_KEY", "").strip():
        return "groq"
    if os.getenv("ELEVENLABS_API_KEY", "").strip():
        return "elevenlabs"
    if os.getenv("GEMINI_API_KEY", "").strip():
        return "gemini"
    return "whisper"


def speech_to_text_unavailable_reason() -> Optional[str]:
    """Why a caption-less video cannot be transcribed with the current settings, or None.

    Lets the pipeline stop before downloading audio it has no way to transcribe.
    """
    provider = transcribe_provider()
    effective = _resolve_auto_stt() if provider == "auto" else provider
    if effective != "whisper" or _whisper_installed():
        return None
    if provider == "auto":
        return (
            "No YouTube captions and no speech-to-text set up. "
            "Add a Groq, ElevenLabs or Gemini key in Settings. " + WHISPER_INSTALL_HINT
        )
    return "Local Whisper is selected but not installed. " + WHISPER_INSTALL_HINT


def _whisper_windows(media_path: str) -> Tuple[float, List[Tuple[float, Optional[float]]]]:
    """Media duration (0 if unknown) and (start, length) windows covering it.

    Short or unmeasurable media gets one open-ended window: the whole file in one pass.
    """
    try:
        duration = _probe_media_duration(media_path)
    except Exception as e:
        print(f"[transcribe/local] cannot read audio duration ({e}), transcribing in one pass", flush=True)
        return 0.0, [(0.0, None)]
    if duration <= WHISPER_CHUNK_SECONDS:
        return duration, [(0.0, None)]
    windows: List[Tuple[float, Optional[float]]] = []
    start = 0.0
    while start < duration:
        windows.append((start, float(WHISPER_CHUNK_SECONDS)))
        start += WHISPER_CHUNK_SECONDS
    return duration, windows


def _transcribe_local_whisper(
    media_path: str,
    language: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Dict:
    """Run faster-whisper on this machine (CPU or CUDA GPU if available)."""

    try:
        from faster_whisper import WhisperModel  # type: ignore
    except ImportError as e:
        raise RuntimeError("faster-whisper is not installed. " + WHISPER_INSTALL_HINT) from e

    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("CANCELLED_BY_USER")

    device = _resolve_device()
    try:
        return _run_whisper(WhisperModel, media_path, device, language, cancel_event)
    except (RuntimeError, ValueError, OSError) as e:
        # A GPU that passed detection can still fail on first use: a driver or library mismatch,
        # or ValueError on float16 for older cards such as the GTX 10 series.
        if device != "cuda" or "CANCELLED_BY_USER" in str(e) or local_whisper_device() == "cuda":
            raise
        print(f"[transcribe/local] CUDA failed ({e}), retrying on CPU", flush=True)
        return _run_whisper(WhisperModel, media_path, "cpu", language, cancel_event)


LANGUAGE_SAMPLE_SECONDS = 30  # Whisper reads the language from one 30-second piece
LANGUAGE_SAMPLE_COUNT = 5
LANGUAGE_LOCK_MIN_PROBABILITY = 0.4


def _detect_spoken_language(model, audio_path: str) -> Optional[Tuple[str, float]]:
    """Language and mean probability over several pieces of the speech in this audio.

    faster-whisper only looks at the first 30 seconds. On a stream that is often music, alerts
    or silence, so it guesses at random, and the guess is then used for the whole video.
    Returns ("", 0.0) when there is no speech, or None when the check could not run.
    """
    try:
        import numpy as np
        from faster_whisper.audio import decode_audio  # type: ignore
        from faster_whisper.vad import get_speech_timestamps  # type: ignore

        audio = decode_audio(audio_path)
        spoken = [audio[c["start"]:c["end"]] for c in get_speech_timestamps(audio)]
        if not spoken:
            return "", 0.0
        speech = np.concatenate(spoken)
        size = LANGUAGE_SAMPLE_SECONDS * 16000
        # The last piece may be too short to tell a language from, so use it only when it is all there is.
        starts = list(range(0, max(1, len(speech) - size + 1), size))
        count = min(LANGUAGE_SAMPLE_COUNT, len(starts))
        picked = [starts[i * (len(starts) - 1) // max(1, count - 1)] for i in range(count)]
        totals: Dict[str, float] = {}
        for start in picked:
            for lang, prob in model.detect_language(audio=speech[start:start + size])[2]:
                totals[lang] = totals.get(lang, 0.0) + float(prob)
        best = max(totals, key=lambda lang: totals[lang])
        return best, totals[best] / count
    except Exception as e:
        print(f"[transcribe/local] language check skipped ({e})", flush=True)
        return None


def _run_whisper(
    whisper_model_cls,
    media_path: str,
    device: str,
    language: Optional[str],
    cancel_event: Optional[threading.Event],
) -> Dict:
    compute_type = "float16" if device == "cuda" else "int8"
    total_dur, windows = _whisper_windows(media_path)
    whisper_model_name = resolve_local_whisper_model(duration_s=total_dur, device=device)
    print(f"[transcribe/local] faster-whisper model={whisper_model_name} device={device}", flush=True)

    model = whisper_model_cls(whisper_model_name, device=device, compute_type=compute_type)

    transcribe_kwargs = {
        "language": language,
        "beam_size": 5,
        "condition_on_previous_text": False,
        "word_timestamps": True,
    }
    if local_whisper_vad_filter():
        transcribe_kwargs["vad_filter"] = True
        transcribe_kwargs["vad_parameters"] = local_whisper_vad_parameters()
    else:
        transcribe_kwargs["vad_filter"] = False

    if len(windows) > 1:
        print(f"[transcribe/local] transcribing {len(windows)} windows of {WHISPER_CHUNK_SECONDS}s", flush=True)

    segments: List[Dict] = []
    words: List[Dict] = []
    duration = 0.0
    with tempfile.TemporaryDirectory() as tmpdir:
        for index, (offset, length) in enumerate(windows):
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("CANCELLED_BY_USER")
            audio = media_path
            if length is not None:
                audio = os.path.join(tmpdir, f"window_{index:03d}.wav")
                _run_ffmpeg(
                    [
                        "ffmpeg", "-y", "-loglevel", "error",
                        "-ss", f"{offset:.3f}", "-t", f"{length:.3f}",
                        "-i", media_path,
                        "-vn", "-ac", "1", "-ar", "16000",
                        audio,
                    ],
                    cancel_event=cancel_event,
                )
            window_kwargs = dict(transcribe_kwargs)
            detected = None
            if transcribe_kwargs.get("language") is None:
                detected = _detect_spoken_language(model, audio)
                if detected and detected[0]:
                    window_kwargs["language"] = detected[0]
            segments_iter, info = model.transcribe(audio=audio, **window_kwargs)
            window_dur = float(getattr(info, "duration", 0.0) or 0.0)
            total_dur = total_dur or window_dur
            chunk_segs = 0
            for s in segments_iter:
                if cancel_event is not None and cancel_event.is_set():
                    raise RuntimeError("CANCELLED_BY_USER")
                end = float(s.end) + offset
                if total_dur > 0:
                    pct = min(100.0, end / total_dur * 100)
                    print(f"[transcribe/local] {end:.1f}s / {total_dur:.1f}s ({pct:.1f}%)", flush=True)

                seg_words = [
                    {"start": round(w["start"] + offset, 3), "end": round(w["end"] + offset, 3), "text": w["text"]}
                    for w in _normalize_word_items(getattr(s, "words", None) or [])
                ]
                words.extend(seg_words)
                seg_start = seg_words[0]["start"] if seg_words else float(s.start) + offset
                seg_end = seg_words[-1]["end"] if seg_words else end
                segments.append({
                    "start": round(seg_start, 3),
                    "end": round(max(seg_start + 0.05, seg_end), 3),
                    "text": (s.text or "").strip(),
                })
                chunk_segs += 1
            if transcribe_kwargs.get("language") is None:
                if detected is not None:
                    det_lang, det_prob = detected
                    lock = det_prob >= LANGUAGE_LOCK_MIN_PROBABILITY
                else:
                    det_lang = str(getattr(info, "language", "") or "").strip()
                    try:
                        det_prob = float(getattr(info, "language_probability", 1.0) or 0.0)
                    except (TypeError, ValueError):
                        det_prob = 0.0
                    lock = chunk_segs > 0 or det_prob >= LANGUAGE_LOCK_MIN_PROBABILITY
                if det_lang and lock:
                    transcribe_kwargs["language"] = det_lang
                    if len(windows) > 1:
                        print(
                            f"[transcribe/local] locked auto-detected language={det_lang} for remaining windows",
                            flush=True,
                        )
            duration = max(duration, offset + window_dur)
            if audio != media_path:
                os.remove(audio)

    duration = duration or (segments[-1]["end"] if segments else 0.0)
    print(f"[transcribe/local] {len(segments)} segments, {len(words)} words, {duration:.0f}s of audio", flush=True)
    result: Dict = {"duration": duration, "segments": segments}
    if words:
        result["words"] = words
    return result


GEMINI_CHUNK_SECONDS = 600  # 10 minutes: one request per chunk keeps the JSON response complete


def _probe_media_duration(path: str) -> float:
    """Return a media file's duration in seconds via ffprobe."""
    out = _run_ffmpeg(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            path,
        ],
        timeout=60,
    ).stdout.strip()
    return float(out)


def _split_audio_chunks(audio_path: str, tmp_dir: str) -> List[Tuple[str, float]]:
    """Cut audio into <=10-minute pieces, returning (path, offset_seconds) pairs.

    An empty list means the audio could not be measured or split (no ffprobe,
    unusual codec), so the caller should fall back to one whole-file request.
    """
    try:
        duration = _probe_media_duration(audio_path)
    except Exception as e:
        print(f"[transcribe/gemini] cannot read audio duration ({e}), sending one request", flush=True)
        return []
    if duration <= GEMINI_CHUNK_SECONDS:
        return [(audio_path, 0.0)]

    chunks: List[Tuple[str, float]] = []
    offset = 0.0
    index = 0
    while offset < duration:
        chunk_path = os.path.join(tmp_dir, f"chunk_{index:03d}.mp3")
        try:
            _run_ffmpeg([
                "ffmpeg", "-y", "-loglevel", "error",
                "-ss", f"{offset:.3f}",
                "-t", f"{GEMINI_CHUNK_SECONDS:.3f}",
                "-i", audio_path,
                "-c", "copy",
                chunk_path,
            ])
        except RuntimeError as e:
            print(f"[transcribe/gemini] chunk split failed ({e}), sending one request", flush=True)
            return []
        if not os.path.exists(chunk_path) or os.path.getsize(chunk_path) == 0:
            return []
        chunks.append((chunk_path, offset))
        offset += GEMINI_CHUNK_SECONDS
        index += 1
    return chunks


def _transcribe_local_gemini(
    media_path: str,
    language: Optional[str] = None,
    on_status: Optional[Callable[[str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Dict:
    """Transcribe audio using Gemini Multimodal Audio API, one <=10 min chunk per request."""
    try:
        from google.genai import types
    except ImportError as e:
        raise RuntimeError(
            "google-genai is required for LOCAL_TRANSCRIBE_PROVIDER=gemini. Install it with:\n"
            "    pip install google-genai"
        ) from e

    # Validate Gemini API key upfront before spending time extracting audio
    gemini_api_key = require_gemini_key()
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("CANCELLED_BY_USER")

    if on_status:
        on_status("extracting_audio")

    with tempfile.TemporaryDirectory() as tmpdir:
        audio_path = os.path.join(tmpdir, "audio.mp3")
        # Extract audio as 16kHz mono MP3
        cmd = [
            "ffmpeg", "-y", "-loglevel", "error",
            "-i", media_path,
            "-vn",
            "-ac", "1",
            "-ar", "16000",
            "-c:a", "libmp3lame", "-b:a", "64k",
            audio_path,
        ]
        _run_ffmpeg(cmd)

        audio_size = os.path.getsize(audio_path)
        print(f"[transcribe/gemini] extracted audio: {audio_size / 1024 / 1024:.1f} MB", flush=True)

        chunks = _split_audio_chunks(audio_path, tmpdir) or [(audio_path, 0.0)]
        print(f"[transcribe/gemini] transcribing {len(chunks)} audio chunk(s)", flush=True)

        lang_instruction = f" The audio language is {language}." if language else ""
        prompt = f"""Transcribe this audio file verbatim with accurate timestamps for each sentence or dialogue segment.{lang_instruction}

Return a valid JSON object matching this schema:
{{
  "duration": <total duration in seconds as float>,
  "segments": [
    {{
      "start": <start timestamp in seconds as float>,
      "end": <end timestamp in seconds as float>,
      "text": "<transcribed text for this segment>"
    }}
  ]
}}

Rules:
- Capture every spoken sentence verbatim with natural sentence breaks.
- Transcribe faithfully in the spoken language actually heard; never substitute or translate into an unrelated script.
- Ensure 'start' and 'end' are numbers in seconds (e.g. 0.0, 14.5).
- Do not skip parts of the audio or summarize.
- Output pure JSON only.
"""

        from .llm import GEMINI_AUDIO_TIMEOUT_MS, build_gemini_client

        client = build_gemini_client(gemini_api_key, timeout_ms=GEMINI_AUDIO_TIMEOUT_MS)
        model_name = gemini_model()
        segments: List[Dict] = []
        total_duration = 0.0
        uploaded_names: List[str] = []
        try:
            for chunk_index, (chunk_path, offset) in enumerate(chunks, 1):
                if cancel_event is not None and cancel_event.is_set():
                    raise RuntimeError("CANCELLED_BY_USER")
                if on_status:
                    on_status("uploading")
                print(
                    f"[transcribe/gemini] uploading chunk {chunk_index}/{len(chunks)} to Gemini Files API...",
                    flush=True,
                )
                uploaded_file = client.files.upload(file=chunk_path)
                uploaded_names.append(uploaded_file.name)

                # Wait for file to become ACTIVE if still processing
                import time
                for _ in range(30):
                    if cancel_event is not None and cancel_event.is_set():
                        raise RuntimeError("CANCELLED_BY_USER")
                    if not uploaded_file.state or uploaded_file.state.name == "ACTIVE":
                        break
                    if uploaded_file.state.name == "FAILED":
                        raise RuntimeError("Gemini audio file processing failed on server.")
                    print("[transcribe/gemini] waiting for audio file to be ready...", flush=True)
                    time.sleep(2)
                    uploaded_file = client.files.get(name=uploaded_file.name)

                if on_status:
                    on_status("transcribing_gemini")

                print(
                    f"[transcribe/gemini] generating transcription for chunk "
                    f"{chunk_index}/{len(chunks)} with model={model_name} (this may take 15-45s)...",
                    flush=True,
                )
                try:
                    from .llm import gemini_generate_with_fallback
                    response = gemini_generate_with_fallback(
                        client,
                        contents=[uploaded_file, prompt],
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            temperature=0.1,
                            max_output_tokens=8192,
                        ),
                        log_prefix="[transcribe/gemini]",
                        cancel_event=cancel_event,
                    )
                    raw_text = response.text or "{}"
                    clean_json = re.sub(r"^```(?:json)?\s*", "", raw_text.strip(), flags=re.MULTILINE)
                    clean_json = re.sub(r"\s*```$", "", clean_json.strip(), flags=re.MULTILINE)
                    data = json.loads(clean_json)
                except json.JSONDecodeError as e:
                    if len(chunks) > 1:
                        raise RuntimeError(
                            f"Gemini returned invalid JSON for audio chunk {chunk_index}/{len(chunks)}: {e}"
                        ) from e
                    raise RuntimeError(
                        "Gemini returned invalid JSON for the audio and it could not be retried in "
                        "smaller chunks (is ffprobe installed?). "
                        "Set LOCAL_TRANSCRIBE_PROVIDER=groq or whisper to use another provider."
                    ) from e

                chunk_last_end = 0.0
                for s in data.get("segments", []):
                    try:
                        start = float(s.get("start", 0.0)) + offset
                        end = float(s.get("end", 0.0)) + offset
                        text = str(s.get("text", "")).strip()
                    except (ValueError, TypeError):
                        continue
                    if text and end > start:
                        segments.append({"start": start, "end": end, "text": text})
                        chunk_last_end = max(chunk_last_end, end - offset)

                chunk_duration = float(data.get("duration", 0.0) or 0.0)
                total_duration = max(total_duration, offset + max(chunk_duration, chunk_last_end))
                print(
                    f"[transcribe/gemini] chunk {chunk_index}/{len(chunks)} done, "
                    f"{len(segments)} segments so far",
                    flush=True,
                )
        finally:
            for file_name in uploaded_names:
                try:
                    client.files.delete(name=file_name)
                except Exception as e:
                    print(f"[transcribe/gemini] warning deleting remote file: {e}", flush=True)

    segments.sort(key=lambda segment: float(segment["start"]))
    duration = total_duration
    if duration <= 0.0 and segments:
        duration = segments[-1]["end"]

    print(f"[transcribe/gemini] {len(segments)} segments, {duration:.0f}s of audio (gemini)", flush=True)
    return {"duration": duration, "segments": segments}
