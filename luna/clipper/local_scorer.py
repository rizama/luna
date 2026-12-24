# Copyright (C) 2026 Miqdad
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# This file is part of Luna. See LICENSE and NOTICE at the repository root.

"""Zero-API local highlight detection using YouTube heatmap, audio dynamics, reactions, and transcript cues.

Runs offline without any LLM API key by scoring transcript windows across independent signals:
  1. YouTube Most Replayed heatmap peaks (when present).
  2. Audio loudness jumps relative to a 90s rolling median baseline + 2-4 kHz vocal excitement.
  3. YouTube ASR reaction markers (screaming, laughter, cheering, gasps) preserved before caption cleanup.
  4. Language-aware high-signal emotional/hook cues, repeated-word bursts, and relative speech-rate spikes.
  5. Timeline zone stratification, strict zero-overlap spacing, and lexical diversity to prevent repetition.
"""
import bisect
import math
import os
import re
import subprocess
import time
from typing import Dict, List, Optional, Sequence, Set, Tuple

from .text_boundaries import (
    detect_content_type,
    ends_sentence,
    has_hanging_ending,
    has_weak_opening,
    is_orphan_tail_fragment,
    is_question_ending,
    is_short_setup_ending,
    next_segment_continues_thought,
    refine_clip_segment_bounds,
    segment_topics_texttiling,
)


_ID_STRONG_HOOK_RE = re.compile(
    r"\b("
    r"anjir|anjay|astaga|astagfirullah|gila|parah|kocak|ngakak|buset|waduh|gokil|kaget|"
    r"rahasia|ternyata|beneran|seriusan|ketipu|nyesel|bahaya|tolong|kabur|mati|hancur|"
    r"meledak|curiga|marah|berantem|aneh|sumpah|ya\s+ampun|ampun|woy|wei|serem|ngeri|"
    r"panik|curang|kalah|menang|plot\s+twist|kok\s+bisa|kenapa\s+bisa|bisa[- ]bisanya|"
    r"haha+|wkwk+|hehe+|fatal|mustahil|bongkar|ketahuan|gagal\s+total|luar\s+biasa|"
    r"bokap|nyokap|bocorin|kenyataannya|aslinya|faktanya|parahnya|lucunya|gilanya|anehnya|sialnya|ironisnya"
    r")\b",
    re.IGNORECASE,
)

_EN_STRONG_HOOK_RE = re.compile(
    r"\b("
    r"oh\s+my\s+god|omg|wtf|what\s+the\s+(?:hell|heck|actual)|no\s+way|holy\s+(?:cow|moly|smoke)|"
    r"insane|crazy|unbelievable|hilarious|shocking|plot\s+twist|ridiculous|betrayed|"
    r"secret|exposed|disaster|ruined|impossible|terrifying|screaming|clutch|jackpot|"
    r"scam|freaking|massive|worst\s+mistake|mind\s+blown|are\s+you\s+kidding|wait\s+a\s+second|"
    r"mistake|truth\s+is|here'?s\s+why|nobody\s+talks\s+about|real\s+reason|biggest\s+lie|turns\s+out|never\s+do\s+this"
    r")\b",
    re.IGNORECASE,
)

_STORY_SETUP_RE = re.compile(
    r"\b("
    r"dulu\s+(?:gua|gue|aku)\s+pernah|waktu\s+(?:gua|gue|aku|itu)|pas\s+(?:gua|gue|aku)|pernah\s+(?:gak|nggak|ga)\s+sih|"
    r"ceritanya\s+gini|awal\s+mula(?:nya)?|kejadiannya|suatu\s+hari|bayangin\s+(?:aja|deh)|bayangkan|sampai\s+akhirnya|"
    r"i\s+remember\s+when|one\s+time\s+i|back\s+when|years\s+ago|this\s+one\s+time|imagine\s+if|picture\s+this|"
    r"craziest\s+part|so\s+what\s+happened\s+was|until\s+one\s+day"
    r")\b",
    re.IGNORECASE,
)

_CONTRAST_TWIST_RE = re.compile(
    r"\b("
    r"padahal|ternyata|kenyataannya|aslinya|faktanya|orang\s+(?:mikir|kira)|kebanyakan\s+orang|masalahnya|"
    r"yang\s+bikin\s+kaget|bukannya|justru|gilanya|anehnya|parahnya|lucunya|ironisnya|sialnya|bocorin|"
    r"turns\s+out|the\s+truth\s+is|in\s+reality|most\s+people\s+think|everyone\s+thinks|the\s+problem\s+is|"
    r"here'?s\s+the\s+catch|here\s+is\s+the\s+catch|nobody\s+tells\s+you|nobody\s+talks\s+about|biggest\s+lie|"
    r"instead\s+of|ironically|worst\s+part|little\s+did|contrary\s+to"
    r")\b",
    re.IGNORECASE,
)

_CONFESSION_OPINION_RE = re.compile(
    r"\b("
    r"jujur\s+(?:ya|aja)|terus\s+terang|sumpah\s+demi|menurut\s+(?:gua|gue)\s+pribadi|"
    r"(?:gua|gue|aku)\s+nyesel|kesalahan\s+terbesar|rahasia\s+yang|jangan\s+pernah|percuma\s+(?:lu|elo|kamu)|"
    r"bodohnya\s+(?:gua|gue)|yang\s+paling\s+parah|(?:gak|nggak|ga)\s+ada\s+yang\s+bilang|"
    r"to\s+be\s+honest|honestly|confession|biggest\s+mistake|i\s+regret|never\s+do\s+this|stop\s+doing|"
    r"unpopular\s+opinion|hard\s+truth|the\s+secret\s+is|my\s+biggest\s+regret"
    r")\b",
    re.IGNORECASE,
)

_DIALOGUE_QUOTE_RE = re.compile(
    r"\b(?:"
    r"(?:dia|mereka|bos|bokap|nyokap|temen|orangnya)\s+(?:bilang|ngomong|teriak|nanya|jawab)|"
    r"(?:gua|gue|aku)\s+(?:bilang|jawab|tanya|teriak)|"
    r"(?:he|she|they)\s+(?:said|told\s+me|asked|yelled|screamed)|"
    r"i\s+(?:told\s+(?:him|her|them)|asked\s+(?:him|her|them)|replied)"
    r")\b",
    re.IGNORECASE,
)

_STAKES_NUMBERS_RE = re.compile(
    r"(?:"
    r"\b\d+(?:[.,]\d+)?\s*(?:%|persen|percent|ribu|juta|miliar|milyar|triliun|million|billion|thousand|kali|tahun|bulan|minggu|hari|jam|menit|detik|rp)\b|"
    r"(?:rp\.?|\$|usd)\s*\d+"
    r")",
    re.IGNORECASE,
)

_PROMO_FILLER_RE = re.compile(
    r"\b("
    r"jangan\s+lupa\s+(?:like|subscribe|komen|comment|follow|share)|"
    r"subscribe\s+(?:dulu|ya|channel)|tekan\s+tombol\s+lonceng|"
    r"link\s+(?:ada\s+)?di\s+(?:deskripsi|description|bio)|"
    r"kode\s+promo|promo\s+code|use\s+code|sponsored\s+by|sponsor\s+hari\s+ini|"
    r"terima\s+kasih\s+sudah\s+menonton|thanks\s+for\s+watching|welcome\s+back\s+to\s+my\s+channel|"
    r"halo\s+guys\s+kembali\s+lagi"
    r")\b",
    re.IGNORECASE,
)

_ID_LANG_MARKER_RE = re.compile(
    r"\b("
    r"yang|ini|itu|aku|gua|gue|lu|lo|kita|kamu|enggak|gak|ga|nggak|udah|sudah|banget|"
    r"nih|sih|dong|kan|kok|buat|sama|kalau|kalo|tapi|terus|bisa|ada|orang|gimana|"
    r"kenapa|bukan|jangan|mau|lagi|aja|saja|bang|mas|cuy|bro|yuk|emang|memang|jadi"
    r")\b",
    re.IGNORECASE,
)

_EN_LANG_MARKER_RE = re.compile(
    r"\b("
    r"the|this|that|you|your|with|from|have|has|was|were|are|they|them|their|"
    r"would|could|should|about|what|when|where|here|there|because|going|"
    r"don't|can't|won't|it's|you're|we're|they're|didn't|doesn't|isn't|aren't"
    r")\b",
    re.IGNORECASE,
)

_REPEATED_WORD_BURST_RE = re.compile(r"\b([a-zA-Z]{2,12})(?:[\s,!?.]+\1){1,}\b", re.IGNORECASE)

_INLINE_REACTION_PATTERNS: Tuple[Tuple[re.Pattern, str], ...] = (
    (re.compile(r"\[\s*(?:berteriak|teriak|jerit|scream(?:ing)?|shout(?:ing)?|yell(?:ing)?)\s*\]", re.IGNORECASE), "scream"),
    (re.compile(r"\[\s*(?:tertawa|tawa|ketawa|laugh(?:ter|ing)?|giggle|chuckle)\s*\]", re.IGNORECASE), "laugh"),
    (re.compile(r"\[\s*(?:bersorak|sorak|tepuk\s*tangan|cheer(?:ing)?|applause|clap(?:ping)?)\s*\]", re.IGNORECASE), "cheer"),
    (re.compile(r"\[\s*(?:terkesiap|kaget|gasp(?:ing)?)\s*\]", re.IGNORECASE), "gasp"),
)

_REACTION_WEIGHTS: Dict[str, float] = {
    "scream": 1.35,
    "laugh": 1.15,
    "cheer": 1.00,
    "gasp": 0.95,
}

_FOCUS_STOPWORDS = frozenset({
    "yang", "dan", "atau", "dari", "untuk", "dengan", "pada", "dalam", "ada", "ini", "itu",
    "the", "and", "for", "with", "from", "that", "this", "are", "was", "were", "have", "has",
    "clip", "clips", "klip", "video", "moment", "momen", "bagian", "part", "find", "cari",
})

_CONTENT_STOPWORDS = _FOCUS_STOPWORDS | frozenset({
    "aku", "gua", "gue", "kamu", "kita", "mereka", "sama", "tapi", "kalau", "kalo", "terus",
    "udah", "sudah", "bisa", "lagi", "aja", "saja", "gak", "enggak", "nggak", "bukan", "jangan",
    "you", "your", "they", "them", "their", "what", "when", "where", "here", "there", "just",
    "like", "yeah", "okay", "guys", "bro", "nih", "sih", "kan", "kok", "dong", "banget",
})


def _percentile(values: List[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * max(0.0, min(1.0, pct))
    lo = int(math.floor(k))
    hi = min(len(ordered) - 1, lo + 1)
    frac = k - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


def compute_audio_signals(media_path: Optional[str], duration: float) -> Tuple[List[float], List[float], List[float]]:
    """Stream per-second normalized (loudness_jump, excite_2_4k, contrast_burst) via FFmpeg + NumPy (<5 MB RAM)."""
    n_secs = max(1, int(math.ceil(max(1.0, duration))))
    zeros = [0.0] * n_secs
    # Extreme multi-hour broadcasts > 4h skip full stream decode; heatmap + reactions drive scoring
    if not media_path or not os.path.isfile(media_path) or duration > 14400.0:
        return zeros, list(zeros), list(zeros)

    proc = None
    try:
        import numpy as np  # type: ignore

        sr = 8000
        chunk_bytes = sr * 4
        cmd = [
            "ffmpeg", "-y", "-loglevel", "error",
            "-i", media_path,
            "-vn", "-ac", "1", "-ar", str(sr),
            "-f", "f32le", "-",
        ]
        freqs = np.fft.rfftfreq(sr, d=1.0 / sr)
        band_mask = (freqs >= 2000.0) & (freqs <= 4000.0)
        has_band = bool(np.any(band_mask))

        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if proc.stdout is None:
            return zeros, list(zeros), list(zeros)

        deadline = time.monotonic() + min(90.0, max(18.0, duration * 0.015))
        timed_out = False
        rms_vals: List[float] = []
        band_vals: List[float] = []
        max_chunks = max(n_secs + 4, 2)

        while len(rms_vals) < max_chunks:
            if time.monotonic() > deadline:
                timed_out = True
                break
            buf = bytearray()
            while len(buf) < chunk_bytes:
                piece = proc.stdout.read(chunk_bytes - len(buf))
                if not piece:
                    break
                buf.extend(piece)
            if len(buf) < chunk_bytes:
                break
            sec_pcm = np.frombuffer(buf, dtype=np.float32)
            rms_vals.append(float(math.sqrt(float(np.mean(sec_pcm * sec_pcm)) + 1e-9)))
            if has_band:
                spec = np.abs(np.fft.rfft(sec_pcm))
                band_vals.append(float(np.mean(spec[band_mask])))
            else:
                band_vals.append(0.0)

        actual_secs = min(n_secs, len(rms_vals))
        if timed_out and actual_secs < n_secs - 2:
            print(
                f"[local_scorer/audio] audio signal analysis truncated at {actual_secs}/{n_secs}s (deadline reached)",
                flush=True,
            )
        if actual_secs < 2:
            return zeros, list(zeros), list(zeros)

        rms_arr = np.asarray(rms_vals[:actual_secs], dtype=np.float32)
        band_arr = np.asarray(band_vals[:actual_secs], dtype=np.float32)

        # Rolling 90s median so steadily loud songs do not dominate; stride-sampled on >20m files to stay O(N).
        med_all = max(float(np.median(rms_arr)), 1e-4)
        jumps = np.zeros(actual_secs, dtype=np.float32)
        half_win = 45
        stride = 1 if actual_secs <= 1200 else 3
        for i in range(actual_secs):
            lo = max(0, i - half_win)
            hi = min(actual_secs, i + half_win + 1)
            base = max(float(np.median(rms_arr[lo:hi:stride])), med_all * 0.5, 1e-4)
            jumps[i] = max(0.0, (float(rms_arr[i]) - base) / base)

        band_base = max(float(np.percentile(band_arr, 65)), 1e-4)
        excite = np.clip((band_arr / band_base) - 1.0, 0.0, 3.0) / 3.0

        # Silence-then-burst detector catches sharp laughter/gasp/scream punchlines right after pauses.
        contrast_raw = np.zeros(actual_secs, dtype=np.float32)
        for i in range(1, actual_secs):
            lo_prev = max(0, i - 3)
            prev_min = float(np.min(rms_arr[lo_prev:i]))
            boost = 1.2 if rms_arr[i] > med_all * 1.15 else 0.65
            contrast_raw[i] = max(0.0, (float(rms_arr[i]) - prev_min) / med_all) * boost

        j_norm = float(np.percentile(jumps, 95)) or 1.0
        jump_norm = np.clip(jumps / max(j_norm, 0.4), 0.0, 1.0)
        c_norm = float(np.percentile(contrast_raw, 95)) or 1.0
        contrast_norm = np.clip(contrast_raw / max(c_norm, 0.5), 0.0, 1.0)

        pad = [0.0] * max(0, n_secs - actual_secs)
        return (
            (jump_norm.tolist() + pad)[:n_secs],
            (excite.tolist() + pad)[:n_secs],
            (contrast_norm.tolist() + pad)[:n_secs],
        )
    except Exception:
        return zeros, list(zeros), list(zeros)
    finally:
        if proc is not None:
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except Exception:
                pass
            try:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=2)
            except Exception:
                pass


def _compute_audio_timeline(media_path: Optional[str], duration: float) -> Tuple[List[float], List[float]]:
    """Backwards-compatible wrapper returning (loudness_jump, excite_2_4k_score)."""
    jump, excite, _ = compute_audio_signals(media_path, duration)
    return jump, excite


def compute_heatmap_prominence(heatmap: Optional[List[Dict]]) -> List[Dict]:
    """Compute local-median prominence for Most Replayed heatmap buckets so real spikes stand out over flat intros."""
    if not heatmap:
        return []
    if len(heatmap) <= 3:
        out: List[Dict] = []
        for b in heatmap:
            v = float(b.get("value", 0.0))
            out.append({**b, "prom": round(v, 3), "eff": round(v, 3)})
        return out

    enriched: List[Dict] = []
    n_b = len(heatmap)
    starts = [float(b.get("start", 0.0)) for b in heatmap]
    ends = [float(b.get("end", 0.0)) for b in heatmap]
    vals = [float(b.get("value", 0.0)) for b in heatmap]
    for i in range(n_b):
        s_i, e_i, v_i = starts[i], ends[i], vals[i]
        win_lo = s_i - 120.0
        win_hi = e_i + 120.0
        nbrs = [vals[j] for j in range(n_b) if ends[j] >= win_lo and starts[j] <= win_hi]
        base = _percentile(nbrs, 0.50) if nbrs else 0.0
        prom = max(0.0, v_i - base)
        eff = min(1.0, 0.55 * v_i + 0.75 * prom)
        enriched.append({**heatmap[i], "prom": round(prom, 3), "eff": round(eff, 3)})
    return enriched


def detect_heatmap_peaks(
    heatmap: Optional[List[Dict]],
    duration: float = 0.0,
    max_peaks: int = 12,
) -> List[Tuple[float, float, float]]:
    """Return sorted distinct heatmap peaks [(eff_score, raw_value, mid_time)] spaced >= 25s apart."""
    enriched = compute_heatmap_prominence(heatmap)
    if not enriched:
        return []
    candidates: List[Tuple[float, float, float]] = []
    many_buckets = len(enriched) > 3
    for b in enriched:
        s = float(b.get("start", 0.0))
        e = float(b.get("end", s))
        raw_v = float(b.get("value", 0.0))
        eff = float(b.get("eff", raw_v))
        prom = float(b.get("prom", raw_v))
        mid = 0.5 * (s + e)
        if many_buckets and mid < 20.0 and prom < 0.35 and raw_v < 0.85:
            continue
        if eff >= 0.45 or raw_v >= 0.65:
            candidates.append((eff, raw_v, mid))
    candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
    picked: List[Tuple[float, float, float]] = []
    for eff, raw_v, mid in candidates:
        if duration and mid >= duration:
            continue
        if all(abs(mid - prev[2]) >= 25.0 for prev in picked):
            picked.append((eff, raw_v, mid))
        if len(picked) >= max_peaks:
            break
    return picked


def _window_audio_score(series: List[float], s: float, e: float) -> Tuple[float, float]:
    """Return (mean_top_quarter_score, peak_second) for [s, e]."""
    if not series:
        return 0.0, 0.5 * (s + e)
    lo = max(0, int(math.floor(s)))
    hi = min(len(series), max(lo + 1, int(math.ceil(e))))
    sl = series[lo:hi]
    if not sl:
        return 0.0, 0.5 * (s + e)
    best_rel = max(range(len(sl)), key=lambda i: sl[i])
    top_k = max(1, len(sl) // 4)
    mean_top = sum(sorted(sl, reverse=True)[:top_k]) / float(top_k)
    return float(mean_top), float(lo + best_rel) + 0.5


def _heatmap_window_stats(heatmap: Optional[List[Dict]], s: float, e: float) -> Tuple[float, Optional[float]]:
    if not heatmap:
        return 0.0, None
    best_v = 0.0
    best_mid: Optional[float] = None
    for b in heatmap:
        bs, be, bv = float(b.get("start", 0.0)), float(b.get("end", 0.0)), float(b.get("value", 0.0))
        if be <= s or bs >= e:
            continue
        if bv > best_v:
            best_v = bv
            best_mid = 0.5 * (max(s, bs) + min(e, be))
    return best_v, best_mid


def _detect_dominant_language(segments: List[Dict]) -> str:
    """Detect whether the creator primarily speaks Indonesian ('id'), English ('en'), or 'mixed'."""
    sample_step = max(1, len(segments) // 800)
    id_hits = 0
    en_hits = 0
    for seg in segments[::sample_step]:
        txt = str(seg.get("text") or "")
        if not txt:
            continue
        id_hits += len(_ID_LANG_MARKER_RE.findall(txt))
        en_hits += len(_EN_LANG_MARKER_RE.findall(txt))
    if id_hits >= 15 and id_hits >= en_hits * 1.25:
        return "id"
    if en_hits >= 15 and en_hits >= id_hits * 1.25:
        return "en"
    return "mixed"


def _window_language_multiplier(text: str, dom_lang: str, has_reactions: bool, has_focus: bool) -> float:
    """Downweight passive foreign game-cutscene dialogue when the creator speaks another language."""
    if has_focus or dom_lang == "mixed":
        return 1.0
    id_hits = len(_ID_LANG_MARKER_RE.findall(text))
    en_hits = len(_EN_LANG_MARKER_RE.findall(text))
    if dom_lang == "id":
        if en_hits >= 6 and id_hits <= 1 and not has_reactions:
            return 0.42
        if en_hits >= 10 and en_hits > id_hits * 3 and not has_reactions:
            return 0.65
    elif dom_lang == "en":
        if id_hits >= 6 and en_hits <= 1 and not has_reactions:
            return 0.48
    return 1.0


def _collect_reaction_events(segments: List[Dict], reactions: Optional[List[Dict]]) -> List[Tuple[float, str, float]]:
    """Merge explicit reaction events from transcriber with any inline bracket tags in segments."""
    seen: Set[Tuple[int, str]] = set()
    events: List[Tuple[float, str, float]] = []
    for item in reactions or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").lower().strip()
        weight = _REACTION_WEIGHTS.get(kind)
        if not weight:
            continue
        try:
            ts = max(0.0, float(item.get("time", 0.0)))
        except (TypeError, ValueError):
            continue
        key = (int(round(ts * 2.0)), kind)
        if key not in seen:
            seen.add(key)
            events.append((ts, kind, weight))
    for seg in segments:
        txt = str(seg.get("text") or "")
        if "[" not in txt:
            continue
        ts = max(0.0, float(seg.get("start", 0.0)))
        for pat, kind in _INLINE_REACTION_PATTERNS:
            if pat.search(txt):
                key = (int(round(ts * 2.0)), kind)
                if key not in seen:
                    seen.add(key)
                    events.append((ts, kind, _REACTION_WEIGHTS[kind]))
    events.sort(key=lambda x: x[0])
    return events


def _window_reaction_stats(
    reaction_events: List[Tuple[float, str, float]], s: float, e: float
) -> Tuple[float, Optional[float], int]:
    """Return (diminishing_returns_score, peak_time, count) for reactions inside [s, e]."""
    if not reaction_events:
        return 0.0, None, 0
    total_w = 0.0
    count = 0
    best_w = 0.0
    best_t: Optional[float] = None
    for ts, _kind, weight in reaction_events:
        if ts < s - 0.5:
            continue
        if ts > e + 0.5:
            break
        total_w += weight
        count += 1
        if weight > best_w:
            best_w = weight
            best_t = ts
    if count == 0:
        return 0.0, None, 0
    score = 1.0 - math.exp(-0.55 * total_w)
    return score, best_t, count


_ELONGATED_CHAR_RE = re.compile(r"(.)\1{2,}")


def _normalize_elongations(text: str) -> str:
    """Collapse 3+ repeated characters to 1 for regex hook matching without altering source text."""
    return _ELONGATED_CHAR_RE.sub(r"\1", text)


def _segment_excitement_score(text: str, dom_lang: str) -> float:
    """Compute a per-segment excitement + discourse hook score used to pick anchors, climax peaks, and titles."""
    if not text:
        return 0.0
    norm = _normalize_elongations(text)
    id_h = len(_ID_STRONG_HOOK_RE.findall(norm))
    en_h = len(_EN_STRONG_HOOK_RE.findall(norm))
    if dom_lang == "id":
        hook_val = id_h * 1.2 + en_h * 0.45
    elif dom_lang == "en":
        hook_val = en_h * 1.2 + id_h * 0.45
    else:
        hook_val = (id_h + en_h) * 1.0
    story_h = len(_STORY_SETUP_RE.findall(norm))
    contrast_h = len(_CONTRAST_TWIST_RE.findall(norm))
    confess_h = len(_CONFESSION_OPINION_RE.findall(norm))
    stakes_h = min(2, len(_STAKES_NUMBERS_RE.findall(norm)))
    excl = text.count("!")
    quest = text.count("?")
    rep = len(_REPEATED_WORD_BURST_RE.findall(norm))
    return (
        hook_val
        + story_h * 0.90
        + contrast_h * 1.15
        + confess_h * 1.10
        + stakes_h * 0.45
        + excl * 0.85
        + quest * 0.45
        + rep * 0.90
    )


def _content_word_set(text: str) -> Set[str]:
    tokens = re.findall(r"[^\W_\d]{3,}", text.lower(), flags=re.UNICODE)
    return {t for t in tokens if t not in _CONTENT_STOPWORDS}


def _jaccard_similarity(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / float(len(a | b))


def _derive_title(window_segs: List[Dict], language: str, dom_lang: str = "mixed") -> str:
    """Create a clean, readable title from the strongest complete hook sentence in the window."""
    if not window_segs:
        return "Momen Pilihan" if language == "id" else "Key Moment"
    best_txt = ""
    best_sc = -1e9
    for idx, seg in enumerate(window_segs):
        txt = " ".join(str(seg.get("text") or "").split()).strip()
        if not txt or len(txt.split()) < 3 or is_orphan_tail_fragment(txt):
            continue
        sc = _segment_excitement_score(txt, dom_lang)
        lang_m = _window_language_multiplier(txt, dom_lang, has_reactions=False, has_focus=False)
        complete_bonus = 0.35 if ends_sentence(txt) else 0.0
        hanging_pen = -0.35 if has_hanging_ending(txt) else 0.0
        pos_bonus = 0.25 if idx == 0 else (0.15 if idx < 3 else 0.0)
        sc = (sc + complete_bonus + pos_bonus + hanging_pen) * lang_m
        if sc > best_sc:
            best_sc = sc
            best_txt = txt
    if not best_txt:
        for seg in window_segs:
            cand = " ".join(str(seg.get("text") or "").split()).strip()
            if cand and not is_orphan_tail_fragment(cand):
                best_txt = cand
                break
    if not best_txt:
        best_txt = " ".join(str(window_segs[0].get("text") or "").split()).strip()

    # Keep the first complete sentence if the segment contains multiple sentences
    first_sent = re.split(r"(?<=[.!?])\s+", best_txt, maxsplit=1)[0].strip()
    if len(first_sent.split()) >= 3:
        best_txt = first_sent

    words = best_txt.split()
    if len(words) > 8:
        trimmed = words[:8]
        while len(trimmed) > 4 and has_hanging_ending(" ".join(trimmed)):
            trimmed.pop()
        title = " ".join(trimmed).rstrip(",.;:-")
    else:
        title = best_txt.rstrip(",.;:-")
    if title and title[0].islower():
        title = title[0].upper() + title[1:]
    return title[:80] or ("Momen Pilihan" if language == "id" else "Key Moment")


def _extract_focus_terms(focus_prompt: Optional[str]) -> List[str]:
    tokens = [
        tok.lower()
        for tok in re.findall(r"[^\W_]{3,}", str(focus_prompt or ""), flags=re.UNICODE)
    ]
    filtered = [t for t in tokens if t not in _FOCUS_STOPWORDS]
    base = filtered or tokens
    expanded: List[str] = []
    for tok in base:
        if tok not in expanded:
            expanded.append(tok)
        # Add Indonesian/English morphological stem so e.g. "marahan" also matches "marah"/"marahin"
        for suf in ("kannya", "annya", "nya", "kan", "lah", "kah", "ing", "an", "in"):
            if tok.endswith(suf) and len(tok) - len(suf) >= 4:
                stem = tok[: -len(suf)]
                if stem not in _FOCUS_STOPWORDS and stem not in expanded:
                    expanded.append(stem)
                break
    return expanded


def score_segments_locally(
    segments: List[Dict],
    *,
    duration: float,
    num_clips: int = 3,
    min_clip_s: float = 20.0,
    max_clip_s: float = 70.0,
    heatmap: Optional[List[Dict]] = None,
    media_path: Optional[str] = None,
    focus_prompt: Optional[str] = None,
    compile_mode: bool = False,
    clip_language: str = "id",
    reactions: Optional[List[Dict]] = None,
    chapters: Optional[List[Dict]] = None,
    audio_signals: Optional[Tuple[List[float], List[float], List[float]]] = None,
    trace: Optional[Dict] = None,
    signals=None,
) -> List[Dict]:
    """Select diverse, non-overlapping highlights locally using multi-signal acoustic, prominence, and narrative cues.

    ``signals`` is an optional ``signals.StreamSignals`` (chat replay, mediashare
    and donation alerts) for finished livestreams. When present it adds a
    stream-audience score and anchors windows just before each paid alert and chat spike.
    """
    if not segments:
        if trace is not None:
            trace["candidates"] = []
            trace["chosen"] = []
        return []

    eff_duration = float(duration or 0.0)
    if eff_duration <= 0.0:
        eff_duration = max(float(s.get("end", 0.0)) for s in segments)

    if audio_signals is not None:
        loudness, excite, audio_burst = audio_signals
    else:
        loudness, excite, audio_burst = compute_audio_signals(media_path, eff_duration)
    has_audio = any(v > 0.0 for v in loudness) or any(v > 0.0 for v in audio_burst)
    use_stream = signals is not None and signals.has_any()
    enriched_heatmap = compute_heatmap_prominence(heatmap)
    has_heatmap = bool(enriched_heatmap)
    focus_terms = _extract_focus_terms(focus_prompt)
    clean_focus_low = " ".join(str(focus_prompt or "").lower().split())
    dom_lang = _detect_dominant_language(segments)
    reaction_events = _collect_reaction_events(segments, reactions)
    topic_bounds = segment_topics_texttiling(segments)
    content_type = detect_content_type(
        segments, eff_duration, heatmap=heatmap, topic_boundaries=topic_bounds
    )

    n_total = len(segments)
    seg_texts: List[str] = [str(s.get("text") or "") for s in segments]
    seg_match_texts: List[str] = [_normalize_elongations(t) for t in seg_texts]
    seg_lowers: List[str] = [t.lower() for t in seg_texts]
    seg_tokens: List[Set[str]] = [_content_word_set(t) for t in seg_texts]
    df_counts: Dict[str, int] = {}
    for stoks in seg_tokens:
        for tok in stoks:
            df_counts[tok] = df_counts.get(tok, 0) + 1
    max_idf = math.log(n_total + 1.0) + 1.0
    idf_map: Dict[str, float] = {
        tok: (math.log((n_total + 1.0) / (freq + 1.0)) + 1.0) / max_idf
        for tok, freq in df_counts.items()
    }

    # Precompute all per-segment lexical/discourse feature counts once (O(N)) + prefix sums for O(1) window scoring
    def _prefix(vals: List[int]) -> List[int]:
        out = [0] * (len(vals) + 1)
        acc = 0
        for idx_p, val_p in enumerate(vals):
            acc += val_p
            out[idx_p + 1] = acc
        return out

    seg_id_h = [len(_ID_STRONG_HOOK_RE.findall(t)) for t in seg_match_texts]
    seg_en_h = [len(_EN_STRONG_HOOK_RE.findall(t)) for t in seg_match_texts]
    seg_rep_h = [len(_REPEATED_WORD_BURST_RE.findall(t)) for t in seg_match_texts]
    seg_story_h = [len(_STORY_SETUP_RE.findall(t)) for t in seg_match_texts]
    seg_contrast_h = [len(_CONTRAST_TWIST_RE.findall(t)) for t in seg_match_texts]
    seg_confess_h = [len(_CONFESSION_OPINION_RE.findall(t)) for t in seg_match_texts]
    seg_quote_h = [len(_DIALOGUE_QUOTE_RE.findall(t)) for t in seg_match_texts]
    seg_stakes_h = [len(_STAKES_NUMBERS_RE.findall(t)) for t in seg_match_texts]
    seg_promo_h = [1 if _PROMO_FILLER_RE.search(t) else 0 for t in seg_match_texts]
    seg_excl_h = [t.count("!") for t in seg_texts]
    seg_quest_h = [t.count("?") for t in seg_texts]
    seg_words_h = [len(t.split()) for t in seg_texts]
    seg_id_m_h = [len(_ID_LANG_MARKER_RE.findall(t)) for t in seg_match_texts]
    seg_en_m_h = [len(_EN_LANG_MARKER_RE.findall(t)) for t in seg_match_texts]
    seg_big_gap_after = [
        1 if (si + 1 < n_total and (float(segments[si + 1]["start"]) - float(segments[si]["end"])) >= 2.5) else 0
        for si in range(n_total)
    ]
    seg_scene_gap_after = [
        1 if (si + 1 < n_total and (float(segments[si + 1]["start"]) - float(segments[si]["end"])) >= 6.0) else 0
        for si in range(n_total)
    ]

    p_id_h = _prefix(seg_id_h)
    p_en_h = _prefix(seg_en_h)
    p_rep_h = _prefix(seg_rep_h)
    p_story_h = _prefix(seg_story_h)
    p_contrast_h = _prefix(seg_contrast_h)
    p_confess_h = _prefix(seg_confess_h)
    p_quote_h = _prefix(seg_quote_h)
    p_stakes_h = _prefix(seg_stakes_h)
    p_promo_h = _prefix(seg_promo_h)
    p_excl_h = _prefix(seg_excl_h)
    p_quest_h = _prefix(seg_quest_h)
    p_words_h = _prefix(seg_words_h)
    p_id_m_h = _prefix(seg_id_m_h)
    p_en_m_h = _prefix(seg_en_m_h)
    p_scene_gap = _prefix(seg_scene_gap_after)

    seg_focus_hits: List[int] = (
        [sum(lw.count(term) for term in focus_terms) for lw in seg_lowers]
        if focus_terms
        else [0] * n_total
    )
    seg_exc_scores: List[float] = []
    for si in range(n_total):
        if dom_lang == "id":
            hv_s = seg_id_h[si] * 1.2 + seg_en_h[si] * 0.45
        elif dom_lang == "en":
            hv_s = seg_en_h[si] * 1.2 + seg_id_h[si] * 0.45
        else:
            hv_s = (seg_id_h[si] + seg_en_h[si]) * 1.0
        exc_s = (
            hv_s
            + seg_story_h[si] * 0.90
            + seg_contrast_h[si] * 1.15
            + seg_confess_h[si] * 1.10
            + min(2, seg_stakes_h[si]) * 0.45
            + seg_excl_h[si] * 0.85
            + seg_quest_h[si] * 0.45
            + seg_rep_h[si] * 0.90
        )
        if focus_terms:
            exc_s += 2.5 * seg_focus_hits[si]
        seg_exc_scores.append(exc_s)

    # Precompute topic region [t_lo, t_hi) for each segment index so talk/listicle clips stay inside one topic
    topic_spans: List[Tuple[int, int]] = []
    for bi, b_start in enumerate(topic_bounds):
        b_stop = topic_bounds[bi + 1] if bi + 1 < len(topic_bounds) else n_total
        topic_spans.append((b_start, b_stop))
    seg_topic_span: List[Tuple[int, int]] = [(0, n_total)] * n_total
    for t_lo, t_hi in topic_spans:
        for si in range(t_lo, t_hi):
            seg_topic_span[si] = (t_lo, t_hi)

    def _is_natural_break(seg_idx: int) -> bool:
        if str(segments[seg_idx].get("text") or "").rstrip().endswith((".", "!", "?", "\u3002", "\uff01", "\uff1f")):
            return True
        if seg_idx + 1 < len(segments):
            gap = float(segments[seg_idx + 1]["start"]) - float(segments[seg_idx]["end"])
            if gap >= 0.55:
                return True
        return False

    def _opening_hook_score(tok_offset: int, tok_end: int, s0: float) -> float:
        """Score the opening 6 seconds via precomputed features so sharp hooks rank high and preambles drop."""
        stop = min(tok_end + 1, tok_offset + 3)
        head_end = tok_offset + 1
        while head_end < stop and float(segments[head_end]["start"]) - s0 <= 6.5:
            head_end += 1
        sc = 0.0
        if p_quest_h[head_end] - p_quest_h[tok_offset] > 0:
            sc += 0.28
        if p_excl_h[head_end] - p_excl_h[tok_offset] > 0:
            sc += 0.20
        if (p_id_h[head_end] - p_id_h[tok_offset]) + (p_en_h[head_end] - p_en_h[tok_offset]) > 0:
            sc += 0.30
        if (p_story_h[head_end] - p_story_h[tok_offset]) + (p_contrast_h[head_end] - p_contrast_h[tok_offset]) > 0:
            sc += 0.25
        if (p_confess_h[head_end] - p_confess_h[tok_offset]) + (p_stakes_h[head_end] - p_stakes_h[tok_offset]) > 0:
            sc += 0.22
        if _window_reaction_stats(reaction_events, s0 - 0.5, s0 + 7.5)[2] > 0:
            sc += 0.20

        first_txt = seg_texts[tok_offset]
        prev_txt = seg_texts[tok_offset - 1] if tok_offset > 0 else ""
        prev_gap = (s0 - float(segments[tok_offset - 1]["end"])) if tok_offset > 0 else 9.9
        if has_weak_opening(first_txt, prev_txt, prev_gap):
            sc -= 0.28
        if p_promo_h[head_end] - p_promo_h[tok_offset] > 0:
            sc -= 0.40
        return max(0.0, min(1.0, sc))

    def _window_range_features(
        ref_start: int,
        ref_end: int,
        span_dur: float,
        tok_union: Set[str],
        s0: float,
    ) -> Tuple[float, float, float, int, float, Optional[float], float, float, float, float, bool, int, int]:
        """Compute all window text/narrative/opening/arc features in O(1) via precomputed prefix sums."""
        hi = ref_end + 1
        word_cnt = p_words_h[hi] - p_words_h[ref_start]
        wps = word_cnt / max(1.0, span_dur)

        id_hits = p_id_h[hi] - p_id_h[ref_start]
        en_hits = p_en_h[hi] - p_en_h[ref_start]
        rep_hits = p_rep_h[hi] - p_rep_h[ref_start]
        if dom_lang == "id":
            weighted_hooks = id_hits * 1.15 + en_hits * 0.40 + rep_hits * 1.10
        elif dom_lang == "en":
            weighted_hooks = en_hits * 1.15 + id_hits * 0.40 + rep_hits * 1.10
        else:
            weighted_hooks = (id_hits + en_hits) * 0.90 + rep_hits * 1.10

        story_hits = p_story_h[hi] - p_story_h[ref_start]
        contrast_hits = p_contrast_h[hi] - p_contrast_h[ref_start]
        confess_hits = p_confess_h[hi] - p_confess_h[ref_start]
        quote_hits = p_quote_h[hi] - p_quote_h[ref_start]
        stakes_hits = min(3, p_stakes_h[hi] - p_stakes_h[ref_start])
        weighted_narr = (
            story_hits * 1.0
            + contrast_hits * 1.25
            + confess_hits * 1.20
            + quote_hits * 0.95
            + stakes_hits * 0.55
        )
        narrative_score = 1.0 - math.exp(-0.30 * weighted_narr)

        if tok_union:
            top_weights = sorted((idf_map.get(t, 0.5) for t in tok_union), reverse=True)[:10]
            mean_idf = sum(top_weights) / float(len(top_weights))
            vocab_breadth = min(1.0, len(tok_union) / 14.0)
            tfidf_score = max(0.0, min(1.0, mean_idf * 0.7 + vocab_breadth * 0.3))
        else:
            tfidf_score = 0.0

        excl_hits = p_excl_h[hi] - p_excl_h[ref_start]
        quest_hits = p_quest_h[hi] - p_quest_h[ref_start]
        focus_hits = sum(seg_focus_hits[si] for si in range(ref_start, hi)) if focus_terms else 0

        hook_score = 1.0 - math.exp(-0.28 * weighted_hooks)
        punct_score = 1.0 - math.exp(-0.38 * (excl_hits * 1.45 + quest_hits * 0.55))
        end_bonus = 0.03 if ends_sentence(seg_texts[ref_end]) else 0.0
        opening_score = _opening_hook_score(ref_start, ref_end, s0)

        arc_bonus = 0.0
        seg_len = hi - ref_start
        if seg_len >= 3:
            split_idx = ref_start + max(1, seg_len // 3)
            has_setup = (
                (p_quest_h[split_idx] - p_quest_h[ref_start]) > 0
                or (p_story_h[split_idx] - p_story_h[ref_start]) > 0
                or (p_id_h[split_idx] - p_id_h[ref_start]) > 0
                or (p_en_h[split_idx] - p_en_h[ref_start]) > 0
            )
            has_payoff = (
                (p_contrast_h[hi] - p_contrast_h[split_idx]) > 0
                or (p_confess_h[hi] - p_confess_h[split_idx]) > 0
                or (p_quote_h[hi] - p_quote_h[split_idx]) > 0
                or (p_excl_h[hi] - p_excl_h[split_idx]) > 0
            )
            if has_setup and has_payoff:
                arc_bonus = 0.10

        has_promo = (p_promo_h[hi] - p_promo_h[ref_start]) > 0 and focus_hits == 0

        best_seg_sc = 0.0
        best_seg_t: Optional[float] = None
        for si in range(ref_start, hi):
            sc = seg_exc_scores[si]
            if sc > best_seg_sc:
                best_seg_sc = sc
                best_seg_t = float(segments[si]["start"])

        id_m_cnt = p_id_m_h[hi] - p_id_m_h[ref_start]
        en_m_cnt = p_en_m_h[hi] - p_en_m_h[ref_start]
        return (
            hook_score, punct_score, wps, focus_hits, end_bonus, best_seg_t,
            narrative_score, tfidf_score, opening_score, arc_bonus, has_promo,
            id_m_cnt, en_m_cnt,
        )

    def _combine_signals(
        heat_v: float,
        aud_j: float,
        aud_e: float,
        aud_b: float,
        react_v: float,
        hook_v: float,
        narr_v: float,
        tfidf_v: float,
        open_v: float,
        punct_v: float,
        pace_v: float,
        end_bonus: float,
    ) -> float:
        text_energy = (
            0.28 * hook_v
            + 0.28 * narr_v
            + 0.16 * open_v
            + 0.12 * tfidf_v
            + 0.10 * pace_v
            + 0.06 * punct_v
            + end_bonus
        )
        aud_combo = 0.50 * aud_j + 0.25 * aud_e + 0.25 * aud_b
        if content_type == "gaming":
            if has_heatmap and has_audio:
                return 0.34 * heat_v + 0.36 * aud_combo + 0.17 * react_v + 0.13 * text_energy
            if has_heatmap:
                return 0.46 * heat_v + 0.28 * react_v + 0.26 * text_energy
            if has_audio:
                return 0.56 * aud_combo + 0.22 * react_v + 0.22 * text_energy
        else:
            # For talk/listicle, narrative arc, opening hook, reactions, and genuine heatmap spikes work together.
            if has_heatmap and has_audio:
                return 0.16 * heat_v + 0.22 * aud_combo + 0.18 * react_v + 0.44 * text_energy
            if has_heatmap:
                return 0.18 * heat_v + 0.22 * react_v + 0.60 * text_energy
            if has_audio:
                return 0.30 * aud_combo + 0.18 * react_v + 0.52 * text_energy
        # Transcript-only mode: reactions + narrative structure + hooks + lexical specificity + pace.
        if reaction_events:
            return 0.34 * react_v + 0.66 * text_energy
        return 0.90 * text_energy + 0.10 * punct_v

    if compile_mode:
        # Collect compact punchy snippets (4-12s) for compilation mode
        raw_snips: List[Dict] = []
        n = len(segments)
        i = 0
        while i < n:
            s0 = float(segments[i]["start"])
            j = i
            while j + 1 < n and float(segments[j + 1]["end"]) - s0 <= 12.0:
                if float(segments[j]["end"]) - s0 >= 4.0 and _is_natural_break(j):
                    break
                j += 1
            e0 = min(eff_duration or float(segments[j]["end"]), float(segments[j]["end"]) + 0.25)
            d = e0 - s0
            if d >= 2.2:
                heat_v, _ = _heatmap_window_stats(enriched_heatmap, s0, e0)
                aud_j, _ = _window_audio_score(loudness, s0, e0) if has_audio else (0.0, 0.5 * (s0 + e0))
                aud_e, _ = _window_audio_score(excite, s0, e0) if has_audio else (0.0, 0.5 * (s0 + e0))
                aud_b, _ = _window_audio_score(audio_burst, s0, e0) if has_audio else (0.0, 0.5 * (s0 + e0))
                react_v, _, react_cnt = _window_reaction_stats(reaction_events, s0, e0)
                tok_u: Set[str] = set()
                for si_u in range(i, j + 1):
                    tok_u.update(seg_tokens[si_u])
                hook_v, punct_v, wps, focus_hits, end_b, _, narr_v, tfidf_v, open_v, arc_b, _promo, id_m, en_m = _window_range_features(
                    i, j, d, tok_u, s0
                )
                text = " ".join(seg_texts[i : j + 1])
                lang_m = 1.0
                if not focus_hits and dom_lang != "mixed" and not react_cnt:
                    if dom_lang == "id" and en_m >= 6 and id_m <= 1:
                        lang_m = 0.42
                    elif dom_lang == "id" and en_m >= 10 and en_m > id_m * 3:
                        lang_m = 0.65
                    elif dom_lang == "en" and id_m >= 6 and en_m <= 1:
                        lang_m = 0.48
                raw_snips.append({
                    "start": round(s0, 2),
                    "end": round(e0, 2),
                    "heat": heat_v,
                    "aud_j": aud_j,
                    "aud_e": aud_e,
                    "aud_b": aud_b,
                    "react_v": react_v,
                    "hook_v": hook_v,
                    "narr_v": narr_v,
                    "tfidf_v": tfidf_v,
                    "open_v": open_v,
                    "punct_v": punct_v,
                    "wps": wps,
                    "focus_hits": focus_hits,
                    "end_b": end_b + arc_b,
                    "lang_m": lang_m,
                    "note": text[:70].strip(),
                })
            i = max(i + 1, j + 1)

        if not raw_snips:
            return []
        med_wps = max(0.8, _percentile([x["wps"] for x in raw_snips], 0.50))
        p90_wps = max(med_wps + 0.4, _percentile([x["wps"] for x in raw_snips], 0.90))
        for sp in raw_snips:
            pace_v = max(0.0, min(1.0, (sp["wps"] - med_wps * 0.5) / max(0.5, p90_wps - med_wps * 0.5)))
            base = _combine_signals(
                sp["heat"], sp["aud_j"], sp["aud_e"], sp["aud_b"], sp["react_v"],
                sp["hook_v"], sp["narr_v"], sp["tfidf_v"], sp["open_v"],
                sp["punct_v"], pace_v, sp["end_b"],
            )
            sp["raw_rank"] = base * sp["lang_m"] + (1.8 * math.log1p(sp["focus_hits"]) if sp["focus_hits"] else 0.0)

        ranks = [x["raw_rank"] for x in raw_snips]
        lo_r, hi_r = _percentile(ranks, 0.10), max(ranks)
        r_span = max(0.05, hi_r - lo_r)
        for sp in raw_snips:
            norm = max(0.0, min(1.0, (sp["raw_rank"] - lo_r) / r_span))
            sp["score"] = max(48, min(97, int(round(50 + norm * 47))))

        raw_snips.sort(key=lambda x: x["raw_rank"], reverse=True)
        picked: List[Dict] = []
        total_d = 0.0
        target_d = float(max(35.0, min(90.0, max_clip_s)))
        for sp in raw_snips:
            if any(not (sp["end"] <= p["start"] or sp["start"] >= p["end"]) for p in picked):
                continue
            picked.append(sp)
            total_d += sp["end"] - sp["start"]
            if len(picked) >= 12 or total_d >= target_d:
                break
        if not picked:
            return []
        picked.sort(key=lambda x: x["start"])
        avg_rank = sum(p["raw_rank"] for p in picked) / max(1, len(picked))
        best_p = max(picked, key=lambda x: (x["heat"], x["raw_rank"]))
        return [{
            "start_time": picked[0]["start"],
            "end_time": picked[-1]["end"],
            "peak_time": best_p["start"],
            "score": None,
            "title": "",
            "caption": "",
            "clip_mode": "zero_api",
            "signal_tags": ["Compilation", f"{len(picked)} Parts"],
            "_rank_score": round(float(avg_rank), 4),
            "segments": [{"start": p["start"], "end": p["end"], "note": p["note"]} for p in picked],
            "is_compilation": True,
        }]

    # Hook-anchored + multi-signal candidate generation anchored at natural sentence/pause boundaries
    raw_candidates: List[Dict] = []
    seen_cand_spans: Set[Tuple[int, int]] = set()
    n = len(segments)
    seg_starts = [float(s["start"]) for s in segments]
    min_req = min(min_clip_s, max(10.0, eff_duration * 0.6))
    eff_max_s = max(min_req + 5.0, float(max_clip_s))
    soft_max_s = min(98.0, eff_max_s + 8.0)
    is_auto_wide = (eff_max_s - min_req) >= 30.0
    # Apply hard TextTiling topic walls strictly on listicles (never chop continuous podcasts prematurely)
    enforce_topics = content_type == "listicle" and len(topic_spans) > 1
    has_punct_global = any(ends_sentence(str(s.get("text") or "")) for s in segments[: min(n, 40)])

    def _seg_idx_for_time(t_val: float) -> int:
        pos = bisect.bisect_right(seg_starts, t_val) - 1
        return max(0, min(n - 1, pos))

    def _build_signal_tags(
        heat_v: float,
        aud_j: float,
        aud_e: float,
        aud_b: float,
        react_v: float,
        hook_v: float,
        narr_v: float,
        focus_hits: int,
    ) -> List[str]:
        tags: List[str] = []
        if focus_hits > 0:
            tags.append("Topic Match")
        if heat_v >= 0.55:
            tags.append("Most Replayed")
        if react_v >= 0.30:
            tags.append("Reaction")
        if aud_j >= 0.45 or aud_e >= 0.45 or aud_b >= 0.55:
            tags.append("Audio Peak")
        if (hook_v >= 0.40 or narr_v >= 0.45) and len(tags) < 3:
            tags.append("Strong Hook")
        if not tags:
            tags.append("Moment Peak")
        return tags[:3]

    def _append_candidate(ref_start: int, ref_end: int, *, forced_peak: Optional[float] = None, qa_bonus: float = 0.0) -> float:
        key = (ref_start, ref_end)
        if key in seen_cand_spans:
            return float(segments[ref_end]["end"]) - float(segments[ref_start]["start"])
        seen_cand_spans.add(key)
        s0 = float(segments[ref_start]["start"])
        e0 = min(eff_duration or float(segments[ref_end]["end"]), float(segments[ref_end]["end"]) + 0.30)
        span = e0 - s0
        if span < 8.0:
            return span
        tok_union: Set[str] = set()
        for si in range(ref_start, ref_end + 1):
            tok_union.update(seg_tokens[si])

        raw_heat, eff_heat, heat_peak = 0.0, 0.0, None
        if enriched_heatmap:
            for b in enriched_heatmap:
                bs, be = float(b.get("start", 0.0)), float(b.get("end", 0.0))
                if be <= s0 or bs >= e0:
                    continue
                bv = float(b.get("value", 0.0))
                ev = float(b.get("eff", bv))
                if bv > raw_heat:
                    raw_heat = bv
                    heat_peak = 0.5 * (max(s0, bs) + min(e0, be))
                if ev > eff_heat:
                    eff_heat = ev
        heat_v = eff_heat if len(enriched_heatmap) > 3 else raw_heat
        aud_j, aud_peak = _window_audio_score(loudness, s0, e0) if has_audio else (0.0, 0.5 * (s0 + e0))
        aud_e, _ = _window_audio_score(excite, s0, e0) if has_audio else (0.0, 0.5 * (s0 + e0))
        aud_b, burst_peak = _window_audio_score(audio_burst, s0, e0) if has_audio else (0.0, 0.5 * (s0 + e0))
        react_v, react_peak, react_cnt = _window_reaction_stats(reaction_events, s0, e0)
        (
            hook_v, punct_v, wps, focus_hits, end_b, seg_peak,
            narr_v, tfidf_v, open_v, arc_b, has_promo, id_m, en_m,
        ) = _window_range_features(ref_start, ref_end, span, tok_union, s0)
        if clean_focus_low and len(clean_focus_low) >= 4:
            if any(clean_focus_low in seg_lowers[si] for si in range(ref_start, ref_end + 1)) or clean_focus_low in " ".join(seg_lowers[ref_start : ref_end + 1]):
                focus_hits += 3

        lang_m = 1.0
        if not focus_hits and dom_lang != "mixed" and not react_cnt:
            if dom_lang == "id" and en_m >= 6 and id_m <= 1:
                lang_m = 0.42
            elif dom_lang == "id" and en_m >= 10 and en_m > id_m * 3:
                lang_m = 0.65
            elif dom_lang == "en" and id_m >= 6 and en_m <= 1:
                lang_m = 0.48

        if forced_peak is not None and s0 <= forced_peak <= e0:
            peak_t = forced_peak
        elif heat_peak is not None and heat_v >= 0.55:
            peak_t = heat_peak
        elif has_audio and max(aud_j, aud_b) >= 0.45:
            peak_t = burst_peak if aud_b > aud_j else aud_peak
        elif react_peak is not None:
            peak_t = react_peak
        elif seg_peak is not None:
            peak_t = seg_peak
        else:
            peak_t = 0.5 * (s0 + e0)
        peak_t = round(max(s0, min(max(s0, e0 - 5.0), peak_t)), 2)

        raw_candidates.append({
            "start_time": round(max(0.0, s0 - 0.12), 2),
            "end_time": round(e0, 2),
            "peak_time": peak_t,
            "score": None,
            "title": "",
            "caption": "",
            "clip_mode": "zero_api",
            "signal_tags": (
                (signals.window_labels(s0, e0) if use_stream else [])
                + _build_signal_tags(heat_v, aud_j, aud_e, aud_b, react_v, hook_v, narr_v, focus_hits)
            )[:3],
            "_stream": signals.window_score(s0, e0) if use_stream else 0.0,
            "_heat": heat_v,
            "_aud_j": aud_j,
            "_aud_e": aud_e,
            "_aud_b": aud_b,
            "_react_v": react_v,
            "_hook_v": hook_v,
            "_narr_v": narr_v,
            "_tfidf_v": tfidf_v,
            "_open_v": open_v,
            "_punct_v": punct_v,
            "_wps": wps,
            "_focus_hits": focus_hits,
            "_end_b": end_b + qa_bonus + arc_b,
            "_lang_m": lang_m,
            "_has_promo": has_promo,
            "_has_scene_gap": (p_scene_gap[ref_end] - p_scene_gap[ref_start]) > 0,
            "_is_full": span >= min_req,
            "_tokens": tok_union,
        })
        return span

    def _build_window_from(start_idx: int) -> float:
        t_lo, t_hi = seg_topic_span[start_idx] if enforce_topics else (0, n)
        topic_dur = float(segments[t_hi - 1]["end"]) - float(segments[t_lo]["start"]) if t_hi > t_lo else 0.0
        win_lo, win_hi = (t_lo, t_hi) if (enforce_topics and topic_dur >= min_req) else (0, n)

        s0 = float(segments[start_idx]["start"])
        end_idx = start_idx
        opens_with_question = is_question_ending(str(segments[start_idx].get("text") or "")) or (
            start_idx + 1 < win_hi and is_question_ending(str(segments[start_idx + 1].get("text") or ""))
        )
        max_expand = soft_max_s if opens_with_question else eff_max_s
        if is_auto_wide:
            target_sweet_spot = min_req + 0.36 * max(0.0, eff_max_s - min_req)
        else:
            target_sweet_spot = min_req + 0.55 * max(0.0, eff_max_s - min_req)

        while end_idx + 1 < win_hi and float(segments[end_idx + 1]["end"]) - s0 <= max_expand:
            cur_dur = float(segments[end_idx]["end"]) - s0
            cur_txt = str(segments[end_idx].get("text") or "")
            gap_next = float(segments[end_idx + 1]["start"]) - float(segments[end_idx]["end"])
            nxt_txt = str(segments[end_idx + 1].get("text") or "")

            # In natural Auto mode, punchlines with sharp payoffs finish concisely near min_req..35s
            # instead of stretching endlessly; stories still run up to target_sweet_spot/max_expand.
            natural_early_stop = (
                is_auto_wide
                and cur_dur >= min_req + 2.0
                and (not opens_with_question or end_idx > start_idx + 1)
                and _is_natural_break(end_idx)
                and not is_question_ending(cur_txt)
                and not is_short_setup_ending(cur_txt)
                and not next_segment_continues_thought(nxt_txt, gap_next, has_punctuation=has_punct_global, curr_closed=ends_sentence(cur_txt))
                and ("!" in cur_txt or _CONTRAST_TWIST_RE.search(_normalize_elongations(cur_txt)) or gap_next >= 0.85)
            )
            if natural_early_stop:
                break

            if (
                cur_dur >= target_sweet_spot
                and _is_natural_break(end_idx)
                and not is_question_ending(cur_txt)
                and not is_short_setup_ending(cur_txt)
            ):
                if not next_segment_continues_thought(nxt_txt, gap_next, has_punctuation=has_punct_global, curr_closed=ends_sentence(cur_txt)):
                    if not opens_with_question or end_idx > start_idx + 1:
                        break
            end_idx += 1

        peak_cand = max(range(start_idx, end_idx + 1), key=lambda si: seg_exc_scores[si])
        best_peak_si = peak_cand if seg_exc_scores[peak_cand] > 0.0 else None
        ref_start, ref_end = refine_clip_segment_bounds(
            segments,
            start_idx,
            end_idx,
            min_s=min_req,
            target_max_s=eff_max_s,
            soft_max_s=soft_max_s,
            window_start=win_lo,
            window_stop=win_hi,
            peak_idx=best_peak_si,
        )
        qa_bonus = (
            0.05
            if opens_with_question
            and ref_end > ref_start
            and not is_question_ending(str(segments[ref_end].get("text") or ""))
            else 0.0
        )
        return _append_candidate(ref_start, ref_end, qa_bonus=qa_bonus)

    # 1. Listicle exact topic-start anchors
    if enforce_topics:
        for t_lo, _t_hi in topic_spans:
            _build_window_from(t_lo)

    # 2. YouTube chapter boundaries (skip opening intro chapter < 15s on >3m videos)
    if chapters:
        for ch in chapters:
            cs = float(ch.get("start", 0.0))
            if eff_duration > 180.0 and cs < 15.0:
                continue
            _build_window_from(_seg_idx_for_time(cs))

    # 3. Top discourse-hook segment anchors for talk/listicle (gaming keeps lead-up before climax via Step 5)
    if content_type != "gaming":
        hook_anchor_scores: List[Tuple[float, int]] = []
        for si in range(n):
            stxt = seg_texts[si]
            if not stxt or is_orphan_tail_fragment(stxt):
                continue
            hsc = seg_exc_scores[si]
            if hsc >= 0.85:
                prev_t = seg_texts[si - 1] if si > 0 else ""
                prev_g = (float(segments[si]["start"]) - float(segments[si - 1]["end"])) if si > 0 else 9.9
                if not has_weak_opening(stxt, prev_t, prev_g) and not seg_promo_h[si]:
                    hook_anchor_scores.append((hsc, si))
        hook_anchor_scores.sort(key=lambda x: x[0], reverse=True)
        picked_hook_times: List[float] = []
        max_hook_anchors = min(36, max(16, num_clips * 5))
        for _hsc, si in hook_anchor_scores:
            st = float(segments[si]["start"])
            if all(abs(st - prev_t) >= 12.0 for prev_t in picked_hook_times):
                picked_hook_times.append(st)
                _build_window_from(si)
                # Walk back up to 14s without crossing a scene silence gap so hook-climax moments keep their opening setup.
                lead_idx = si
                while (
                    lead_idx > 0
                    and st - float(segments[lead_idx - 1]["start"]) <= 14.0
                    and seg_big_gap_after[lead_idx - 1] == 0
                ):
                    lead_idx -= 1
                if lead_idx < si and not seg_promo_h[lead_idx]:
                    _build_window_from(lead_idx)
            if len(picked_hook_times) >= max_hook_anchors:
                break

    # 4. Reaction burst anchors (lead 12s before laughter/scream to keep joke/play setup intact)
    if reaction_events and n >= 2:
        sorted_rx = sorted(reaction_events, key=lambda x: x[2], reverse=True)
        rx_times: List[float] = []
        for ts, _kind, _w in sorted_rx:
            if all(abs(ts - prev) >= 18.0 for prev in rx_times):
                rx_times.append(ts)
            if len(rx_times) >= max(8, num_clips * 3):
                break
        for r_t in rx_times:
            s_idx = _seg_idx_for_time(max(0.0, r_t - 12.0))
            _build_window_from(s_idx)

    # 4b. Livestream anchors: one window right before each paid alert / mediashare (the setup),
    # and one about half a minute before each chat explosion (viewers type after the moment).
    if use_stream and n >= 2:
        anchors: List[float] = [max(0.0, ev.start - 2.5) for ev in signals.events[:300]]
        spikes = sorted(((v, float(t)) for t, v in enumerate(signals.chat_ratio) if v >= 2.2), reverse=True)
        picked_spikes: List[float] = []
        for _v, t_sec in spikes:
            if all(abs(t_sec - prev) >= 30.0 for prev in picked_spikes):
                picked_spikes.append(t_sec)
            if len(picked_spikes) >= max(6, num_clips * 3):
                break
        anchors.extend(max(0.0, t_sec - 30.0) for t_sec in picked_spikes)
        for anchor in anchors:
            _build_window_from(_seg_idx_for_time(anchor))

    # 5. Heatmap prominence + Acoustic surge anchors for ALL content types (lead-in adapted by type)
    if n >= 2 and (enriched_heatmap or has_audio):
        peak_times: List[Tuple[float, float]] = []
        for eff_v, _raw_v, mid in detect_heatmap_peaks(enriched_heatmap, eff_duration, max_peaks=max(8, num_clips * 3)):
            peak_times.append((eff_v, mid))
        if has_audio:
            n_aud = min(len(loudness), len(excite), len(audio_burst))
            for sec_i in range(n_aud):
                combined_a = 0.50 * loudness[sec_i] + 0.28 * excite[sec_i] + 0.22 * audio_burst[sec_i]
                if combined_a >= 0.45:
                    peak_times.append((combined_a, float(sec_i) + 0.5))
        peak_times.sort(key=lambda x: x[0], reverse=True)
        selected_peaks: List[float] = []
        for _val, pt in peak_times:
            if all(abs(pt - prev) >= 18.0 for prev in selected_peaks):
                selected_peaks.append(pt)
            if len(selected_peaks) >= max(8, num_clips * 3):
                break

        if content_type == "gaming":
            lead_s = min(24.0, max(16.0, min_req * 0.52))
            tail_s = min(22.0, max(10.0, min_req - lead_s + 4.0))
        else:
            lead_s = min(14.0, max(8.0, min_req * 0.42))
            tail_s = max(12.0, min_req - lead_s + 4.0)
        for pt in selected_peaks:
            target_s = max(0.0, pt - lead_s)
            target_e = min(eff_duration or seg_starts[-1] + 5.0, pt + tail_s)
            s_idx = _seg_idx_for_time(target_s)
            e_idx = s_idx
            while e_idx + 1 < n and float(segments[e_idx]["end"]) < target_e:
                e_idx += 1
            pt_idx = _seg_idx_for_time(pt)
            ref_s, ref_e = refine_clip_segment_bounds(
                segments,
                s_idx,
                e_idx,
                min_s=min_req,
                target_max_s=eff_max_s,
                soft_max_s=soft_max_s,
                peak_idx=pt_idx if s_idx <= pt_idx <= e_idx else None,
            )
            _append_candidate(ref_s, ref_e, forced_peak=pt)

    # 6. Baseline sliding sweep so subtle/calm transcripts keep complete timeline coverage
    idx = 0
    while idx < n:
        s0 = float(segments[idx]["start"])
        span = _build_window_from(idx)
        step_target = s0 + max(12.0, span * 0.50)
        nxt = idx + 1
        while nxt < n and float(segments[nxt]["start"]) < step_target:
            nxt += 1
        idx = nxt

    if not raw_candidates:
        if trace is not None:
            trace["candidates"] = []
            trace["chosen"] = []
        return []

    # Calibrate speech pace relative to the video's own median/p90 so dull average talk never saturates
    wps_vals = [c["_wps"] for c in raw_candidates]
    med_wps = max(0.8, _percentile(wps_vals, 0.50))
    p90_wps = max(med_wps + 0.4, _percentile(wps_vals, 0.90))
    wps_floor = med_wps * 0.65

    has_any_focus_hit = bool(focus_terms) and any(c["_focus_hits"] > 0 for c in raw_candidates)

    def _compute_cand_rank(c: Dict) -> None:
        if c["_wps"] < 0.55:
            pace_v = 0.05
        else:
            pace_v = max(0.0, min(1.0, (c["_wps"] - wps_floor) / max(0.45, p90_wps - wps_floor)))
        base = _combine_signals(
            c["_heat"], c["_aud_j"], c["_aud_e"], c["_aud_b"], c["_react_v"],
            c["_hook_v"], c["_narr_v"], c["_tfidf_v"], c["_open_v"],
            c["_punct_v"], pace_v, c["_end_b"],
        )
        if use_stream:
            # The live audience (mediashare, donations, chat floods) is the strongest
            # evidence a stream moment landed, so it carries a third of the rank.
            base = 0.65 * base + 0.35 * c["_stream"] + 0.25 * max(0.0, c["_stream"] - 0.5)
        # Suppress dull channel intros in the opening 35s on videos > 3m unless genuinely viral/focused
        intro_mult = 1.0
        if (
            eff_duration > 180.0
            and c["start_time"] < 35.0
            and c["_focus_hits"] == 0
            and c["_heat"] < 0.75
            and c["_react_v"] < 0.50
        ):
            intro_mult = 0.68
        promo_mult = 0.45 if c.get("_has_promo") else 1.0
        coh_mult = 0.90 if (content_type != "gaming" and c.get("_has_scene_gap")) else 1.0
        total_mult = c["_lang_m"] * intro_mult * promo_mult * coh_mult

        if has_any_focus_hit:
            if c["_focus_hits"] > 0:
                focus_boost = 2.4 * math.log1p(c["_focus_hits"])
                c["_raw_rank"] = base * total_mult + focus_boost
            else:
                c["_raw_rank"] = base * total_mult * 0.22
        else:
            focus_boost = 2.2 * math.log1p(c["_focus_hits"]) if c["_focus_hits"] else 0.0
            c["_raw_rank"] = base * total_mult + focus_boost

    for c in raw_candidates:
        _compute_cand_rank(c)

    # Zero-API does NOT invent arbitrary LLM-style percentages; keep score=None and rank strictly by _raw_rank.
    full_cands = sorted((c for c in raw_candidates if c["_is_full"]), key=lambda x: x["_raw_rank"], reverse=True)
    short_cands = sorted((c for c in raw_candidates if not c["_is_full"]), key=lambda x: x["_raw_rank"], reverse=True)
    ordered_pool = full_cands + short_cands

    def _is_eligible(cand: Dict, picked: List[Dict], min_gap: float, max_jaccard: float) -> bool:
        cs, ce = cand["start_time"], cand["end_time"]
        ctoks = cand["_tokens"]
        for k in picked:
            ks, ke = k["start_time"], k["end_time"]
            # Strict 0% overlap + optional temporal spacing gap
            if cs < ke + min_gap and ks < ce + min_gap:
                return False
            if max_jaccard < 1.0 and _jaccard_similarity(ctoks, k["_tokens"]) > max_jaccard:
                return False
        return True

    chosen: List[Dict] = []
    chosen_ids: Set[int] = set()
    target_min_gap = 8.0

    prox_window = (
        max(45.0, min(180.0, eff_duration / max(1.0, num_clips * 2.5)))
        if (eff_duration >= max(1.0, num_clips * 70.0) and not focus_terms and num_clips >= 2)
        else 0.0
    )
    greedy_pool = ordered_pool[: max(120, num_clips * 25)]
    while len(chosen) < num_clips:
        best_cand: Optional[Dict] = None
        best_eff = -1.0
        for cand in greedy_pool:
            if cand["_raw_rank"] <= best_eff:
                break
            if id(cand) in chosen_ids:
                continue
            if not _is_eligible(cand, chosen, target_min_gap, 0.80):
                continue
            eff_rank = cand["_raw_rank"]
            if chosen:
                for k in chosen:
                    jacc = _jaccard_similarity(cand["_tokens"], k["_tokens"])
                    if jacc > 0.40:
                        eff_rank *= max(0.1, 1.0 - 0.6 * (jacc - 0.40))
            if prox_window > 0.0 and chosen:
                cmid = 0.5 * (cand["start_time"] + cand["end_time"])
                for k in chosen:
                    dist = abs(cmid - 0.5 * (k["start_time"] + k["end_time"]))
                    if dist < prox_window:
                        eff_rank *= 1.0 - 0.05 * (1.0 - dist / prox_window)
            if eff_rank > best_eff:
                best_eff = eff_rank
                best_cand = cand
        if best_cand is None:
            break
        chosen.append(best_cand)
        chosen_ids.add(id(best_cand))

    # Pass 2 & 3 (keep 8s spacing before collapsing gaps on repetitive/single-topic streams)
    for relax_jacc in (1.0,):
        if len(chosen) >= num_clips:
            break
        for cand in ordered_pool:
            if len(chosen) >= num_clips:
                break
            if id(cand) in chosen_ids:
                continue
            if _is_eligible(cand, chosen, target_min_gap, relax_jacc):
                chosen.append(cand)
                chosen_ids.add(id(cand))

    # Pass 4 (short-video fallback): relax spacing while ALWAYS keeping strict 0% overlap
    if len(chosen) < num_clips:
        for cand in ordered_pool:
            if len(chosen) >= num_clips:
                break
            if id(cand) in chosen_ids:
                continue
            if _is_eligible(cand, chosen, 0.0, 0.80):
                chosen.append(cand)
                chosen_ids.add(id(cand))

    # Pass 5 (single-topic fallback): relax lexical Jaccard cap while keeping strict 0% overlap
    if len(chosen) < num_clips:
        for cand in ordered_pool:
            if len(chosen) >= num_clips:
                break
            if id(cand) in chosen_ids:
                continue
            if _is_eligible(cand, chosen, 0.0, 1.0):
                chosen.append(cand)
                chosen_ids.add(id(cand))

    def _unused_timeline_gaps() -> List[Tuple[float, float]]:
        t_start = float(segments[0]["start"])
        t_end = max(eff_duration, float(segments[-1]["end"]))
        sorted_c = sorted(chosen, key=lambda x: x["start_time"])
        gaps: List[Tuple[float, float]] = []
        cursor = t_start
        for item in sorted_c:
            if float(item["start_time"]) > cursor + 0.5:
                gaps.append((cursor, float(item["start_time"])))
            cursor = max(cursor, float(item["end_time"]))
        if t_end > cursor + 0.5:
            gaps.append((cursor, t_end))
        return gaps

    def _fill_unused_gaps(min_gap_dur: float) -> None:
        if len(chosen) >= num_clips or n < 1:
            return
        min_allowed = max(8.0, float(min_gap_dur))
        gap_cands: List[Dict] = []
        for gap_lo, gap_hi in _unused_timeline_gaps():
            if gap_hi - gap_lo < min_allowed:
                continue
            seg_indices = [
                si
                for si in range(n)
                if float(segments[si]["start"]) >= gap_lo + 0.15
                and float(segments[si]["end"]) <= gap_hi - 0.35
            ]
            if not seg_indices:
                continue
            pos = 0
            while pos < len(seg_indices):
                s_idx = seg_indices[pos]
                e_pos = pos
                start_t = float(segments[s_idx]["start"])
                while (
                    e_pos + 1 < len(seg_indices)
                    and float(segments[seg_indices[e_pos + 1]]["end"]) - start_t <= eff_max_s
                ):
                    e_pos += 1
                    cur_d = float(segments[seg_indices[e_pos]]["end"]) - start_t
                    if cur_d >= min_allowed and _is_natural_break(seg_indices[e_pos]):
                        break
                e_idx = seg_indices[e_pos]
                span = float(segments[e_idx]["end"]) - start_t
                if span >= min_allowed:
                    before_len = len(raw_candidates)
                    _append_candidate(s_idx, e_idx)
                    if len(raw_candidates) > before_len:
                        cand = raw_candidates[-1]
                        cand["start_time"] = round(max(gap_lo, float(cand["start_time"])), 2)
                        cand["end_time"] = round(min(gap_hi, float(cand["end_time"])), 2)
                        if cand["end_time"] - cand["start_time"] >= min_allowed:
                            _compute_cand_rank(cand)
                            gap_cands.append(cand)
                step_next = start_t + max(10.0, span * 0.65)
                nxt_pos = pos + 1
                while nxt_pos < len(seg_indices) and float(segments[seg_indices[nxt_pos]]["start"]) < step_next:
                    nxt_pos += 1
                pos = nxt_pos

        gap_cands.sort(key=lambda x: x["_raw_rank"], reverse=True)
        for cand in gap_cands:
            if len(chosen) >= num_clips:
                break
            if _is_eligible(cand, chosen, 0.0, 1.0):
                chosen.append(cand)
                chosen_ids.add(id(cand))

    # Pass 5 (unused gap filler): fill unused stretches strictly without overlapping
    if len(chosen) < num_clips:
        _fill_unused_gaps(min_req)
    if len(chosen) < num_clips:
        short_floor = max(12.0, min(min_req, min_clip_s * 0.6))
        if short_floor < min_req - 0.5:
            _fill_unused_gaps(short_floor)

    chosen.sort(key=lambda x: x["_raw_rank"], reverse=True)
    if trace is not None:
        trace["candidates"] = [
            (round(float(c["start_time"]), 3), round(float(c["end_time"]), 3), round(float(c.get("_raw_rank", 0.0)), 6))
            for c in raw_candidates
        ]
        trace["chosen"] = [
            (round(float(c["start_time"]), 3), round(float(c["end_time"]), 3), round(float(c.get("_raw_rank", 0.0)), 6))
            for c in chosen[:num_clips]
        ]
    return [
        {
            "start_time": c["start_time"],
            "end_time": c["end_time"],
            "peak_time": c["peak_time"],
            "score": None,
            "title": "",
            "caption": "",
            "clip_mode": "zero_api",
            "signal_tags": c.get("signal_tags") or ["Moment Peak"],
            "_rank_score": round(float(c["_raw_rank"]), 4),
        }
        for c in chosen[:num_clips]
    ]


def build_signal_anchor_candidates(
    segments: Sequence[Dict],
    duration: float,
    existing_highlights: Sequence[Dict],
    *,
    heatmap: Optional[List[Dict]] = None,
    reactions: Optional[List[Dict]] = None,
    min_clip_s: float = 20.0,
    max_clip_s: float = 70.0,
    limit: int = 3,
) -> List[Dict]:
    """Build up to `limit` non-overlapping candidate windows around top audience/reaction peaks missed by Stage 1."""
    if not segments or limit <= 0 or (not heatmap and not reactions):
        return []
    n = len(segments)
    seg_starts = [float(s["start"]) for s in segments]
    eff_min = min(min_clip_s, max(12.0, duration * 0.6))
    eff_max = max(eff_min + 5.0, float(max_clip_s))
    soft_max = min(98.0, eff_max + 8.0)

    def _overlaps(s_t: float, e_t: float, items: Sequence[Dict]) -> bool:
        return any(min(e_t, float(it["end_time"])) - max(s_t, float(it["start_time"])) > 0.0 for it in items)

    anchors: List[Tuple[float, float, str]] = []
    for eff_v, _raw_v, mid in detect_heatmap_peaks(heatmap, duration, max_peaks=8):
        if eff_v >= 0.72:
            anchors.append((eff_v, mid, "audience_peak"))

    rx_events = _collect_reaction_events(list(segments), reactions)
    for ts, kind, weight in sorted(rx_events, key=lambda x: x[2], reverse=True):
        if weight >= 1.15:
            anchors.append((0.74 + 0.08 * weight, ts, f"reaction_{kind}"))

    anchors.sort(key=lambda x: x[0], reverse=True)
    added: List[Dict] = []
    for strength, pt, origin in anchors:
        if len(added) >= limit:
            break
        target_s = max(0.0, pt - 14.0)
        target_e = min(duration or seg_starts[-1] + 5.0, pt + max(12.0, eff_min - 10.0))
        s_idx = max(0, min(n - 1, bisect.bisect_right(seg_starts, target_s) - 1))
        e_idx = s_idx
        while e_idx + 1 < n and float(segments[e_idx]["end"]) < target_e:
            e_idx += 1
        pk_i = max(0, min(n - 1, bisect.bisect_right(seg_starts, pt) - 1))
        rf, rl = refine_clip_segment_bounds(
            segments,
            s_idx,
            e_idx,
            min_s=eff_min,
            target_max_s=eff_max,
            soft_max_s=soft_max,
            peak_idx=pk_i if s_idx <= pk_i <= e_idx else None,
        )
        s_t = round(max(0.0, float(segments[rf]["start"]) - 0.15), 2)
        e_t = round(min(duration or float(segments[rl]["end"]) + 0.35, float(segments[rl]["end"]) + 0.35), 2)
        if e_t - s_t < eff_min * 0.85:
            continue
        if _overlaps(s_t, e_t, existing_highlights) or _overlaps(s_t, e_t, added):
            continue
        full_txt = " ".join(str(segments[i].get("text") or "") for i in range(rf, rl + 1)).strip()
        if not full_txt or _PROMO_FILLER_RE.search(full_txt[:220]):
            continue
        open_txt = " ".join(str(segments[i]["text"]) for i in range(rf, min(rl + 1, rf + 2)))[:220]
        close_txt = " ".join(str(segments[i]["text"]) for i in range(max(rf, rl - 1), rl + 1))[:220]
        heat_raw, _ = _heatmap_window_stats(heatmap, s_t, e_t)
        added.append({
            "start_time": s_t,
            "end_time": e_t,
            "peak_time": round(max(s_t, min(max(s_t, e_t - 5.0), pt)), 2),
            "heat_score": round(heat_raw * 100),
            "score": int(round(min(92, max(78, 72 + strength * 18)))),
            "title": "Audience Peak Moment",
            "caption": "",
            "_first_idx": rf,
            "_last_idx": rl,
            "_peak_idx": pk_i if rf <= pk_i <= rl else rf,
            "_hook_opening": f"High audience {origin.replace('_', ' ')}",
            "_payoff_closing": "Peak engagement moment",
            "_opening_text": open_txt,
            "_closing_text": close_txt,
            "_full_text": full_txt[:750],
            "_from_signal_anchor": True,
            "_moment_type": "climax",
        })
    return added
