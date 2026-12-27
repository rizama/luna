# Copyright (C) 2026 Miqdad
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# This file is part of Luna. See LICENSE and NOTICE at the repository root.

"""Pick the transcript stretches worth cutting into short clips.

The model sees numbered transcript segments and answers with segment numbers,
never timestamps. Every clip therefore starts and ends on a segment boundary,
which is where a sentence starts and ends, and the model cannot invent a time
that is not in the video. Long transcripts go to the model in windows.
"""
import bisect
import concurrent.futures
import hashlib
import json
import math
import os
import re
import threading
import time
from typing import Callable, Dict, List, Optional, Set, Tuple

from .config import (
    clip_language as cfg_clip_language,
    llm_concurrency,
    llm_provider,
    local_output_dir,
    normalize_clip_language,
)
from .llm import GeminiFallbackExhaustedError, call_llm, get_last_llm_meta, reset_last_llm_meta
from .local_scorer import (
    _collect_reaction_events,
    _extract_focus_terms,
    build_signal_anchor_candidates,
    compute_audio_signals,
    compute_heatmap_prominence,
    score_segments_locally,
)
from .signals import SIGNAL_PROMPT_RULE, StreamSignals
from .text_boundaries import (
    detect_content_type,
    refine_clip_segment_bounds,
    segment_topics_texttiling,
)

LLMFn = Callable[[str], str]

MIN_CLIP_SECONDS = 15.0
SOFT_MIN_CLIP_SECONDS = 20.0
MAX_CLIP_SECONDS = 60.0
SOFT_MAX_CLIP_SECONDS = 75.0
DEFAULT_AUTO_MIN_CLIP_SECONDS = 20.0
DEFAULT_AUTO_MAX_CLIP_SECONDS = 70.0
SOFT_GRACE_SECONDS = 8.0
WINDOW_CHARS = 40_000
MAX_WINDOW_CHARS = 100_000
MAX_STAGE1_WINDOWS = 12
WINDOW_OVERLAP_SEGMENTS = 16
ATTEMPTS = 3
LEAD_IN = 0.15
TAIL_OUT = 0.35
_STAGE1_CACHE_TTL_S = 30 * 86400

_REACTION_LABELS: Dict[str, str] = {
    "laugh": "LAUGH",
    "scream": "SCREAM",
    "cheer": "CHEER",
    "gasp": "GASP",
}

PROMPT = """You are a senior short-form viral video editor picking high-retention standalone clips from a transcript.

Each transcript line has: its segment number, its start time, optional audience/audio cues, then what was said.
Cues you may see:
{replay_legend}- `[LAUGH]`, `[SCREAM]`, `[CHEER]`, `[GASP]`: speaker or crowd reaction
- `[AUDIO SURGE]`: sudden vocal intensity jump or silence-to-burst moment
- `--- [TOPIC SHIFT] ---` / `--- [CHAPTER: ...] ---`: topic or chapter transition

Pick between {min_count} and {count} distinct viral-potential clips from this section (cluster picks tightly wherever strong moments happen back-to-back; do NOT spread picks evenly across quiet stretches; a later ranking pass will select the final cut). Focus on MOMENTS that hook scrolling strangers:
- High-retention priority: unfiltered emotional reactions, funny banter/punchlines, bold hot takes, heated debates/conflict, surprising confessions, plot twists, tense gaming climaxes/fails, or vivid stories. Insights belong ONLY when anchored by a sharp hook and unexpected payoff (never dry lectures).
- Strictly REJECT: boring greetings/intros (especially 0:00-0:45 channel plugs or "welcome back"), sponsor reads, promo codes, "like & subscribe" reminders, or bland summaries.
- Open immediately on a hook, tension line, provocative question, or story turn (skip dead throat-clearing preamble).
- Deliver ONE complete moment/arc and close STRICTLY AFTER the payoff, answer, or punchline resolves (never stop on an unanswered question or right before a "tapi/karena/makanya/but/because" continuation).
- Match duration naturally to the moment within {low:.0f} to {high:.0f} seconds (hard min {min_s:.0f}s; soft cap {soft_high:.0f}s strictly to finish a punchline cleanly). Let snappy punchlines stay concise (20-35s) and full stories play out naturally (40-70s) without artificial padding.
{strategy_instruction}- Does not overlap another clip you pick.
{focus_instruction}
Score each clip honestly from 0 to 100 based on scroll-stopping hook, emotional/comedic impact, payoff, and standalone clarity.
Set `"standalone": false` if a stranger needs prior video context to understand it, and `"story_complete": false` if it cuts off mid-explanation or before the payoff.
{language_instruction}
{context_header}
Answer with JSON only, in this shape:
{{"clips": [{{"first": <segment number>, "last": <segment number>, "peak": <optional climax segment number inside clip>, "moment_type": "<story|punchline|hot_take|conflict|revelation|climax|insight>", "score": <0-100>, "title": "...", "standalone": true, "story_complete": true}}]}}

Transcript:
{lines}
"""

TOPUP_PROMPT = """You previously selected {have} valid clip(s) from this transcript, so we still need {need} more non-overlapping viral clip(s).

Already selected time ranges (DO NOT repeat or overlap these):
{picked}

Pick {ask} NEW distinct viral moments from the unused parts of the transcript (each {low:.0f} to {high:.0f} seconds, up to {soft_high:.0f}s soft tolerance to finish the last sentence cleanly, complete standalone thoughts, never boring video intros or sponsors, non-overlapping, scored 0-100).
{strategy_instruction}{focus_instruction}{language_instruction}

Answer with JSON only, in this shape:
{{"clips": [{{"first": <segment number>, "last": <segment number>, "peak": <optional climax segment number inside clip>, "moment_type": "<story|punchline|hot_take|conflict|revelation|climax|insight>", "score": <0-100>, "title": "...", "standalone": true, "story_complete": true}}]}}

Transcript:
{lines}
"""

GLOBAL_RANK_PROMPT = """You are the Head Editor making the final cut across ALL candidate clips from an entire video (content type: {content_type}{video_hint}).

Select up to {num_clips} BEST, non-overlapping, diverse viral clips from the candidate list below, ranked from strongest to weakest.
Rules:
- Read EVERY candidate's actual `transcript` text carefully. Judge by the real spoken words and audience signals (`replayed_pct`, `reactions`, `audio_peak`), NEVER blindly trust Stage 1 titles or scores.
- Prioritize irresistible opening hooks (strong first 1-2 lines), genuine emotion/humor/conflict/twists, high stakes, and complete satisfying endings.
- Ruthlessly drop candidates whose `transcript` turns out to be dull filler, slow small-talk, sponsor/promo plugs, or generic channel intros.
- `needs_context` and `may_cut_early` are mild negatives, not grounds for rejection; raw reactions and hot takes often need context. Cut-off endings are fixed later by the boundary polish step, so judge the moment, not the ending.
- Notice `source="audience_peak"` candidates are high-retention spikes detected directly from viewer replays/reactions: promote them if the transcript proves a real viral moment, or reject them if it is an ad/intro.
- Maximize variety: avoid picking two clips covering the same repeated point unless no better distinct moments remain.
- Write `title` and `caption` as casual, punchy social hooks that stop the scroll (never stiff news-style summaries or meta descriptions), while staying 100% factual to the transcript.
{focus_rule}{language_instruction}

Answer with JSON only, using exact candidate `id` integers from the list:
{{"selected": [{{"id": <candidate id>, "score": <0-100>, "title": "...", "caption": "..."}}]}}

Candidates:
{candidates_json}
"""

RESCUE_PROMPT = """We need {need} more distinct non-overlapping viral clip(s) from the unused excerpts below so the user gets {target} complete clips total.

Already selected clips (DO NOT repeat or overlap these time ranges):
{picked}

Focus request: {focus_text}
Rules:
- Prioritize unused excerpts that match the focus request (directly OR closely related angles/stories from the same video if exact mentions are scarce).
- Every clip MUST be a complete, standalone viral moment targeting {low:.0f} to {high:.0f} seconds (minimum {min_s:.0f}s, up to {soft_high:.0f}s tolerance to finish the punchline/explanation cleanly).
- Never pick boring greetings/intros or cut off mid-sentence.
{language_instruction}

Answer with JSON only:
{{"clips": [{{"first": <segment number>, "last": <segment number>, "peak": <optional climax segment number>, "moment_type": "<story|punchline|hot_take|conflict|revelation|climax|insight>", "score": <0-100>, "title": "...", "standalone": true, "story_complete": true}}]}}

Unused Transcript Excerpts:
{lines}
"""

BOUNDARY_POLISH_PROMPT = """You are the Finishing Editor polishing exact start (`first`) and end (`last`) segment boundaries for {num_clips} selected short-form clips.

For each clip below, you are given:
- `[BEFORE]`: up to 6 segments right before the current start
- `[CLIP]`: the currently selected segments (marked `first`..`last`)
- `[AFTER]`: up to 10 segments right after the current end

Your ONLY job is to tighten or extend `first` and `last` so EVERY clip opens on an immediate scroll-stopping hook and finishes its thought/punchline completely:
1. OPENING (`first`): Look at the first 1-3 lines of `[CLIP]` and `[BEFORE]`.
   - If `[CLIP]` begins mid-sentence, with an orphan tail, or misses a 1-2 line question/setup/hook inside `[BEFORE]`, pull `first` earlier into `[BEFORE]`.
   - Conversely, if `[CLIP]` starts with dead throat-clearing or weak filler preamble ("jadi gini ya guys...", "oke lanjut...", "sebenarnya waktu itu kan...") right before the actual hook/conflict line inside `[CLIP]`, advance `first` forward so the clip opens straight on the sharp hook (keeping duration >= {min_s:.0f}s). Never pull in unrelated banter.
2. ENDING (`last`): If `[CLIP]` ends mid-explanation, on an unanswered question, on a short setup ("Oke.", "Semenit."), or right before `[AFTER]` delivers the "tapi/karena/makanya/but/because" payoff or punchline, extend `last` into `[AFTER]` until the speaker genuinely lands the point.
3. DURATION: Keep each clip between {low:.0f}s and {high:.0f}s (allowing up to {soft_high:.0f}s soft tolerance strictly so the final sentence/punchline completes naturally). Do not make clips shorter than {min_s:.0f}s.
4. Keep `first` and `last` strictly within the segment numbers shown for that clip. If the existing bounds are already crisp and complete, return the exact same `first` and `last`.
5. Lines marked with `<-- PEAK` are the clip climax: do not move the bounds so that the PEAK line leaves the clip, and keep 1-2 lines after it.

Answer with JSON only:
{{"polished": [{{"id": <clip id>, "first": <int>, "last": <int>}}]}}

Clips to polish:
{blocks}
"""

COMPILE_PROMPT = """You edit punchy short compilation videos (vertical or landscape reels).
From the numbered transcript lines below, collect ALL short, self-contained moments (each 2 to 14 seconds) that strongly match the requested theme so they can be stitched into one compilation.

Rules:
- Stay tightly aligned to the requested theme{focus_hint}. If the video mixes languages (e.g., Indonesian remarks in an English stream), match relevant spoken lines cleanly.
- Each snippet must start and end cleanly on complete thoughts without overlapping another snippet.
- Return up to {max_per_win} snippets for this window. If none match, return {{"clips": []}}.
{language_instruction}

Answer with JSON only:
{{"title": "<short compilation title>", "clips": [{{"first": <segment number>, "last": <segment number>, "score": <0-100>, "caption": "<3-7 word note>"}}]}}

Transcript:
{lines}
"""


def clip_language_instruction(lang: Optional[str] = None) -> str:
    """Build explicit title/caption output language guidance for 'id' or 'en'."""
    resolved = normalize_clip_language(lang) or cfg_clip_language()
    if resolved == "en":
        return (
            "Write every clip title (at most 8 words) and caption (1-2 short, punchy, "
            "conversational sentences, no hashtags, no emoji) strictly in natural English "
            "fit for TikTok/Reels/Shorts. Open directly with the sharpest hook, conflict, "
            "reaction, or takeaway that stops the scroll or sparks comments. Do NOT write "
            "dry summaries or meta lead-ins like \"In this clip, the speaker explains...\" "
            "or \"This video discusses...\". Stay 100% factual to the transcript (never "
            "invent claims or numbers). Even if parts of the transcript are in another "
            "language or non-Latin script, translate and adapt cleanly into natural English."
        )
    return (
        "Write every clip title (at most 8 words) and caption (1-2 short, punchy, "
        "conversational sentences, no hashtags, no emoji) strictly in casual, natural "
        "Indonesian (Bahasa Indonesia) like a TikTok/Reels/Shorts creator, NOT stiff "
        "textbook KBBI or news-article prose. Use easy everyday phrasing naturally "
        "(e.g. \"ternyata\", \"bikin\", \"gak\", \"cuma\", \"parah\", \"serius\" sparingly; "
        "never cringey/alay). Title must be a sharp, active curiosity hook accurate to "
        "the clip. Caption must open straight with the most interesting hook, conflict, "
        "reaction, or fact that stops the scroll or invites comments. Do NOT use stiff "
        "report/summary lead-ins like \"Video ini membahas...\", \"Pembicara "
        "menjelaskan...\", \"Berikut adalah momen...\", \"Di klip ini ia mengatakan...\", "
        "or \"Hal ini menunjukkan...\". Stay 100% factual to the transcript (never invent "
        "claims or numbers). Even if the transcript is in English or uses non-Latin "
        "script, translate and adapt every clip title and caption cleanly into natural "
        "Indonesian."
    )

_EMOJI = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF‍️⭐⭕⬛⬜⤴⤵]"
)
_HASHTAG = re.compile(r"(?<!\w)#\w+")
_DASH = re.compile(r"\s*[—–]\s*")


def clean_caption(caption: Optional[str]) -> str:
    """Strip emoji and hashtags, turn em and en dashes into commas."""
    if not caption:
        return ""
    text = _EMOJI.sub("", str(caption))
    text = _HASHTAG.sub("", text)
    text = _DASH.sub(", ", text)
    text = re.sub(r"([!?.,;:]),", r"\1", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text.strip(" ,;:")


def _windows(segments: List[Dict]) -> List[range]:
    """Split segment indexes into large 64k-100k windows capped near MAX_STAGE1_WINDOWS, overlapping cleanly."""
    total_chars = sum(len(str(s.get("text") or "")) + 20 for s in segments)
    win_chars = max(
        WINDOW_CHARS,
        min(MAX_WINDOW_CHARS, math.ceil(total_chars / MAX_STAGE1_WINDOWS)),
    )
    windows: List[range] = []
    start = 0
    while start < len(segments):
        size, end = 0, start
        while end < len(segments) and (end == start or size + len(segments[end]["text"]) + 16 <= win_chars):
            size += len(segments[end]["text"]) + 16
            end += 1
        windows.append(range(start, end))
        if end >= len(segments):
            break
        start = max(start + 1, end - WINDOW_OVERLAP_SEGMENTS)
    return windows


def _salvage_truncated_clips(raw: str, start_idx: int) -> List[Dict]:
    """Salvage complete clip objects from a truncated JSON response containing 'clips': [...]."""
    sub = raw[start_idx:]
    m = re.search(r'"clips"\s*:\s*\[', sub)
    if not m:
        return []
    pos = start_idx + m.end()
    decoder = json.JSONDecoder()
    salvaged: List[Dict] = []
    n = len(raw)
    while pos < n:
        while pos < n and raw[pos] in " \t\r\n,":
            pos += 1
        if pos >= n or raw[pos] == "]":
            break
        try:
            obj, next_pos = decoder.raw_decode(raw, pos)
        except json.JSONDecodeError:
            break
        if isinstance(obj, dict):
            salvaged.append(obj)
        pos = next_pos
    return salvaged


def _parse(raw: str) -> List[Dict]:
    """Read the model's JSON, tolerating code fences, surrounding prose, or truncated tail clips."""
    first, last = raw.find("{"), raw.rfind("}")
    if first < 0:
        raise ValueError(f"no JSON object in the reply: {raw[:200]!r}")
    if last >= first:
        try:
            clips = json.loads(raw[first:last + 1]).get("clips")
        except json.JSONDecodeError as exc:
            salvaged = _salvage_truncated_clips(raw, first)
            if salvaged:
                print(
                    f"[highlights] salvaged {len(salvaged)} complete clip(s) from truncated JSON response",
                    flush=True,
                )
                return salvaged
            raise ValueError(f"malformed JSON in the reply: {exc}") from exc
        if not isinstance(clips, list):
            raise ValueError("the reply has no clips list")
        return [c for c in clips if isinstance(c, dict)]
    salvaged = _salvage_truncated_clips(raw, first)
    if salvaged:
        print(
            f"[highlights] salvaged {len(salvaged)} complete clip(s) from truncated JSON response",
            flush=True,
        )
        return salvaged
    raise ValueError(f"incomplete JSON object in the reply: {raw[:200]!r}")


def _call_highlight_api_with_raw(
    prompt: str,
    llm_fn: LLMFn = call_llm,
    cancel_event: Optional[threading.Event] = None,
) -> Tuple[List[Dict], str]:
    """Ask the model and return (parsed_clips, raw_text), retrying parse/transient issues without multiplying cascades."""
    error: Optional[Exception] = None
    for attempt in range(ATTEMPTS):
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("CANCELLED_BY_USER")
        if attempt:
            time.sleep(2 * attempt)
        try:
            raw = llm_fn(prompt, cancel_event=cancel_event) if llm_fn is call_llm else llm_fn(prompt)
            return _parse(raw), raw
        except GeminiFallbackExhaustedError as e:
            # All Gemini fallback models already failed; do not multiply the entire cascade by ATTEMPTS.
            print(f"[highlights] Gemini fallback cascade exhausted: {e}", flush=True)
            raise RuntimeError(f"The AI model could not pick clips: {e}") from e
        except Exception as e:  # provider errors and bad JSON are both worth a retry
            if str(e) == "CANCELLED_BY_USER":
                raise
            error = e
            print(f"[highlights] attempt {attempt + 1}/{ATTEMPTS} failed: {e}", flush=True)
    raise RuntimeError(f"The AI model could not pick clips: {error}")


def call_highlight_api(
    prompt: str,
    llm_fn: LLMFn = call_llm,
    cancel_event: Optional[threading.Event] = None,
) -> List[Dict]:
    """Ask the model, retrying parse/transient issues without multiplying full Gemini fallback cascades."""
    clips, _raw = _call_highlight_api_with_raw(prompt, llm_fn=llm_fn, cancel_event=cancel_event)
    return clips


def _sleep_cancelable(seconds: float, cancel_event: Optional[threading.Event] = None) -> None:
    if seconds <= 0.0:
        return
    if cancel_event is None:
        time.sleep(seconds)
        return
    deadline = time.monotonic() + seconds
    while True:
        if cancel_event.is_set():
            raise RuntimeError("CANCELLED_BY_USER")
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            break
        time.sleep(min(0.25, rem))


def _resolve_stage1_cache_dir(stage1_cache_dir: Optional[str], resolved_llm_fn: LLMFn) -> Optional[str]:
    if stage1_cache_dir is not None:
        return stage1_cache_dir or None
    if resolved_llm_fn is call_llm and os.getenv("LUNA_STAGE1_CACHE", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    ):
        return os.path.join(local_output_dir(), "llm_cache", "stage1")
    return None


def _read_stage1_cache(cache_dir: Optional[str], cache_key: str) -> Optional[Tuple[List[Dict], Dict]]:
    if not cache_dir:
        return None
    path = os.path.join(cache_dir, f"{cache_key}.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            payload = json.load(f)
        created_at = float(payload.get("created_at", 0.0))
        if created_at <= 0.0 or (time.time() - created_at) > _STAGE1_CACHE_TTL_S:
            return None
        if str(payload.get("finish_reason") or "").upper() == "MAX_TOKENS":
            return None
        raw_text = payload.get("raw_text")
        if not isinstance(raw_text, str) or not raw_text.strip():
            return None
        clips = _parse(raw_text)
        meta = {
            "model_used": payload.get("model_used"),
            "finish_reason": payload.get("finish_reason"),
            "output_tokens": payload.get("output_tokens"),
            "thoughts_tokens": payload.get("thoughts_tokens"),
        }
        return clips, meta
    except Exception:
        return None


def _write_stage1_cache(cache_dir: Optional[str], cache_key: str, raw_text: str, meta: Dict) -> None:
    if (
        not cache_dir
        or not isinstance(raw_text, str)
        or not raw_text.strip()
        or str(meta.get("finish_reason") or "").upper() == "MAX_TOKENS"
    ):
        return
    tmp_path = None
    try:
        os.makedirs(cache_dir, exist_ok=True)
        dest = os.path.join(cache_dir, f"{cache_key}.json")
        tmp_path = f"{dest}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "created_at": time.time(),
                    "model_used": meta.get("model_used"),
                    "finish_reason": meta.get("finish_reason"),
                    "output_tokens": meta.get("output_tokens"),
                    "thoughts_tokens": meta.get("thoughts_tokens"),
                    "raw_text": raw_text,
                },
                f,
                ensure_ascii=False,
            )
        os.replace(tmp_path, dest)
    except Exception as cache_err:
        print(f"[highlights/cache] failed writing Stage 1 cache: {cache_err}", flush=True)
        if tmp_path and os.path.isfile(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _has_llm_credentials() -> bool:
    """Return True when the active LLM provider has a non-empty API key configured."""
    import os
    provider = llm_provider()
    if provider == "openai":
        return bool(os.getenv("OPENAI_API_KEY", "").strip())
    if provider == "gemini":
        return bool(os.getenv("GEMINI_API_KEY", "").strip())
    if provider == "antigravity":
        from .antigravity_acp import is_available
        return is_available()
    return False


def _heatmap_max(heatmap: Optional[List[Dict]], start: float, end: float) -> float:
    if not heatmap:
        return 0.0
    best = 0.0
    for bucket in heatmap:
        bs = float(bucket.get("start", 0.0))
        be = float(bucket.get("end", 0.0))
        if be <= start or bs >= end:
            continue
        bv = float(bucket.get("value", 0.0))
        if bv > best:
            best = bv
    return best


def _heatmap_peak_time(heatmap: Optional[List[Dict]], start: float, end: float, hook_dur: float = 5.0) -> Optional[float]:
    if not heatmap or end <= start:
        return None
    best_v = 0.0
    best_mid: Optional[float] = None
    prefer_after = start + min(3.0, max(0.0, (end - start) * 0.25))
    for bucket in heatmap:
        bs = float(bucket.get("start", 0.0))
        be = float(bucket.get("end", 0.0))
        if be <= start or bs >= end:
            continue
        mid = 0.5 * (max(start, bs) + min(end, be))
        bv = float(bucket.get("value", 0.0))
        ranked = bv + (0.04 if mid >= prefer_after else 0.0)
        if bv >= 0.55 and ranked > best_v:
            best_v = ranked
            best_mid = mid
    if best_mid is None:
        return None
    hi = max(start, end - hook_dur)
    return round(max(start, min(hi, best_mid - hook_dur * 0.4)), 2)


def _is_explicit_false(value: object) -> bool:
    """True when an LLM boolean field explicitly marks a clip as False / 'false' / 'no'."""
    if value is False:
        return True
    if isinstance(value, str) and value.strip().lower() in ("false", "no", "0"):
        return True
    return False


def _strategy_instruction(content_type: str) -> str:
    if content_type == "gaming":
        return (
            "- picks genuine viral gameplay moments (tense chases, hilarious fails, clutch plays, unexpected twists, "
            "or explosive reactions) with 15-25s of setup lead-up before the climax plus aftermath reaction. "
            "`[REPLAYED XX%]` tags are ONLY an optional secondary hint; NEVER blindly pick intro/menu/sponsor spikes without real action or reaction\n"
        )
    if content_type == "listicle":
        return (
            "- keeps each clip focused on ONE complete list item or highlight between `--- [TOPIC SHIFT] ---` markers "
            "(never stitch the end of one item with the start of the next item)\n"
        )
    return (
        "- prioritizes high-retention viral moments (heated debates, funny banter, bold confessions, plot twists, "
        "shocking stories, sharp Q&A payoffs, or counter-intuitive takes), staying within `--- [TOPIC SHIFT] ---` boundaries unless the exact same story continues\n"
    )


def _to_highlight(
    clip: Dict,
    segments: List[Dict],
    window: range,
    duration: float,
    heatmap: Optional[List[Dict]] = None,
    *,
    content_type: str = "talk",
    allow_incomplete: bool = False,
    min_clip_s: float = MIN_CLIP_SECONDS,
    max_clip_s: float = MAX_CLIP_SECONDS,
    soft_max_s: float = SOFT_MAX_CLIP_SECONDS,
) -> Optional[Dict]:
    """Turn segment numbers into a clip on segment boundaries, inside the length limits."""
    try:
        first, last = int(clip["first"]), int(clip["last"])
    except (KeyError, TypeError, ValueError):
        return None
    first, last = max(first, window.start), min(last, window.stop - 1)
    if first > last:
        return None
    raw_peak_idx: Optional[int] = None
    if clip.get("peak") is not None:
        try:
            pk_cand = int(clip["peak"])
            if first <= pk_cand <= last:
                raw_peak_idx = pk_cand
        except (TypeError, ValueError):
            pass
    # Snap start/end to clean complete sentences, avoiding mid-question/hanging cuts and blind chops.
    first, last = refine_clip_segment_bounds(
        segments,
        first,
        last,
        min_s=min_clip_s,
        target_max_s=max_clip_s,
        soft_max_s=soft_max_s,
        window_start=window.start,
        window_stop=window.stop,
        peak_idx=raw_peak_idx,
    )
    if raw_peak_idx is not None and not (first <= raw_peak_idx <= last):
        print(
            f"[highlights] peak_idx={raw_peak_idx} forced outside [{first}, {last}] during boundary refine",
            flush=True,
        )
    # A little air around the words so the first and last syllables are not clipped,
    # while skipping clamp if neighbouring auto-captions intentionally overlap.
    start = max(0.0, segments[first]["start"] - LEAD_IN)
    if first > 0 and segments[first - 1]["end"] <= segments[first]["start"]:
        start = max(start, segments[first - 1]["end"])
    end = segments[last]["end"] + TAIL_OUT
    if last + 1 < len(segments) and segments[last + 1]["start"] >= segments[last]["end"]:
        end = min(end, segments[last + 1]["start"])
    if duration:
        end = min(end, duration)
    if end <= start + 0.5:
        return None
    try:
        sub_keys = ("hook_score", "emotion_score", "payoff_score", "standalone_score")
        sub_vals = [clip.get(k) for k in sub_keys]
        if all(v is not None for v in sub_vals):
            total_sub = sum(max(0.0, min(25.0, float(v))) for v in sub_vals)
            score = max(0, min(100, int(round(total_sub))))
        else:
            score = max(0, min(100, int(round(float(clip.get("score", 50))))))
    except (TypeError, ValueError):
        try:
            score = max(0, min(100, int(round(float(clip.get("score", 50))))))
        except (TypeError, ValueError):
            score = 50
    standalone_false = _is_explicit_false(clip.get("standalone"))
    incomplete_false = _is_explicit_false(clip.get("story_complete"))
    if standalone_false:
        score = max(0, score - 8)
    if incomplete_false:
        score = max(0, score - 8)
    heat = _heatmap_max(heatmap, start, end)

    peak_time = _heatmap_peak_time(heatmap, start, end) if content_type == "gaming" else None
    if peak_time is None and clip.get("peak") is not None:
        try:
            pk = int(clip["peak"])
            if first <= pk <= last:
                peak_time = round(max(start, min(max(start, end - 5.0), segments[pk]["start"])), 2)
        except (TypeError, ValueError):
            pass
    if peak_time is None:
        peak_time = round(max(start, min(max(start, end - 5.0), start + (end - start) * 0.62)), 2)

    if raw_peak_idx is not None and first <= raw_peak_idx <= last:
        resolved_peak_idx = raw_peak_idx
    else:
        resolved_peak_idx = min(
            range(first, last + 1),
            key=lambda i: abs(0.5 * (float(segments[i]["start"]) + float(segments[i]["end"])) - float(peak_time)),
        )

    title = clean_caption(clip.get("title")) or "Highlight"
    open_txt = " ".join(str(segments[i]["text"]) for i in range(first, min(last + 1, first + 2)))[:220]
    close_txt = " ".join(str(segments[i]["text"]) for i in range(max(first, last - 1), last + 1))[:220]
    full_txt = " ".join(str(segments[i]["text"]) for i in range(first, last + 1)).strip()[:2500]
    moment_type = str(clip.get("moment_type") or "").strip()[:32]
    return {
        "start_time": round(start, 2),
        "end_time": round(end, 2),
        "peak_time": peak_time,
        "heat_score": round(heat * 100),
        "score": score,
        "title": title,
        "caption": clean_caption(clip.get("caption")) or title,
        "_first_idx": first,
        "_last_idx": last,
        "_peak_idx": resolved_peak_idx,
        "_hook_opening": clean_caption(clip.get("hook_opening"))[:180],
        "_payoff_closing": clean_caption(clip.get("payoff_closing"))[:180],
        "_opening_text": open_txt,
        "_closing_text": close_txt,
        "_full_text": full_txt,
        "_moment_type": moment_type,
        "_standalone": not standalone_false,
        "_story_complete": not incomplete_false,
    }


def _anchor_to_stream_events(
    highlights: List[Dict],
    segments: List[Dict],
    signals: StreamSignals,
    *,
    soft_max_s: float,
) -> List[Dict]:
    """Pull a clip's start back to include the mediashare/donation it reacts to, and label its signals.

    The model and the boundary polish both cut on speech, so a clip often opens
    on the streamer's reaction and loses the viewer's video that caused it.
    """
    from .signals import MEDIASHARE_LEAD_IN_S

    starts = [float(seg["start"]) for seg in segments]
    out: List[Dict] = []
    for h in highlights:
        h = dict(h)
        s_t, e_t = float(h["start_time"]), float(h["end_time"])
        ev_start = signals.mediashare_start_before(s_t, e_t)
        if ev_start is not None:
            target = max(0.0, ev_start - MEDIASHARE_LEAD_IN_S)
            idx = max(0, bisect.bisect_right(starts, target) - 1)
            new_s = round(max(0.0, starts[idx] - LEAD_IN), 2)
            others = [o for o in highlights if o is not None and o.get("start_time") != h.get("start_time")]
            fits = (e_t - new_s) <= soft_max_s + 10.0
            clear = not any(float(o["end_time"]) > new_s and float(o["start_time"]) < s_t for o in others)
            if new_s < s_t and fits and clear:
                h["start_time"] = new_s
                if h.get("peak_time") is not None and float(h["peak_time"]) < new_s:
                    h["peak_time"] = new_s
        labels = signals.window_labels(float(h["start_time"]), e_t)
        if labels:
            existing = [t for t in (h.get("signal_tags") or []) if t not in labels]
            h["signal_tags"] = (labels + existing)[:3]
        out.append(h)
    return out


def _drop_overlaps(highlights: List[Dict]) -> List[Dict]:
    """Keep the higher-scored clip and reject any overlapping time ranges."""
    kept: List[Dict] = []
    for h in sorted(highlights, key=lambda h: h["score"], reverse=True):
        length = h["end_time"] - h["start_time"]
        if length <= 0:
            continue
        if all(
            min(h["end_time"], k["end_time"]) - max(h["start_time"], k["start_time"]) <= 0.0
            for k in kept
        ):
            kept.append(h)
    return kept


def _has_unused_span(highlights: List[Dict], duration: float, min_span_s: float = MIN_CLIP_SECONDS) -> bool:
    """True when there is at least one uncovered stretch long enough for a new clip."""
    if not highlights:
        return duration >= min_span_s
    cursor = 0.0
    for h in sorted(highlights, key=lambda item: item["start_time"]):
        if h["start_time"] - cursor >= min_span_s:
            return True
        cursor = max(cursor, h["end_time"])
    return (duration - cursor) >= min_span_s


def _format_ts(seconds: float) -> str:
    mins, secs = divmod(max(0.0, seconds), 60)
    return f"{int(mins):02d}:{secs:04.1f}"


def _heatmap_line_badge(
    heatmap: Optional[List[Dict]],
    start: float,
    end: float,
    *,
    content_type: str = "talk",
) -> str:
    """Return [REPLAYED XX%] inline cue using prominence filtering on talk videos and raw heat on gaming."""
    if not heatmap:
        return ""
    best_raw = 0.0
    best_eff = 0.0
    best_prom = 0.0
    for bucket in heatmap:
        bs = float(bucket.get("start", 0.0))
        be = float(bucket.get("end", 0.0))
        if be <= start or bs >= end:
            continue
        rv = float(bucket.get("value", 0.0))
        ev = float(bucket.get("eff", rv))
        pv = float(bucket.get("prom", rv))
        if rv > best_raw:
            best_raw = rv
        if ev > best_eff:
            best_eff = ev
            best_prom = pv
    if content_type == "gaming":
        return f" [REPLAYED {round(best_raw * 100)}%]" if best_raw >= 0.60 else ""
    many_buckets = len(heatmap) > 3
    if many_buckets and start < 20.0 and not (best_prom >= 0.62 and best_raw >= 0.88):
        return ""
    if (many_buckets and best_eff >= 0.60) or (not many_buckets and best_raw >= 0.60):
        return f" [REPLAYED {round(best_raw * 100)}%]"
    return ""


def _format_window_lines(
    segments: List[Dict],
    window: range,
    heatmap: Optional[List[Dict]] = None,
    *,
    include_replayed: bool = True,
    content_type: str = "talk",
    topic_boundaries: Optional[Set[int]] = None,
    chapter_starts: Optional[Dict[int, str]] = None,
    reaction_tags_by_seg: Optional[Dict[int, List[str]]] = None,
    audio_surge_segs: Optional[Set[int]] = None,
    signals: Optional[StreamSignals] = None,
) -> str:
    lines: List[str] = []
    seen_events: set = set()
    use_signals = signals is not None and signals.has_any()
    for i in window:
        if i > window.start:
            if chapter_starts and i in chapter_starts:
                lines.append(f"--- [CHAPTER: {chapter_starts[i]}] ---")
            elif topic_boundaries and i in topic_boundaries:
                lines.append("--- [TOPIC SHIFT] ---")
        seg = segments[i]
        badges: List[str] = []
        if include_replayed and heatmap:
            r_tag = _heatmap_line_badge(heatmap, seg["start"], seg["end"], content_type=content_type)
            if r_tag:
                badges.append(r_tag.strip())
        if reaction_tags_by_seg and i in reaction_tags_by_seg:
            for lbl in reaction_tags_by_seg[i][:2]:
                badges.append(f"[{lbl}]")
        if audio_surge_segs and i in audio_surge_segs:
            badges.append("[AUDIO SURGE]")
        if use_signals:
            sig_tag = signals.line_tags(seg["start"], seg["end"], seen_events=seen_events)
            if sig_tag:
                badges.append(sig_tag)
        tag_str = (" " + " ".join(badges)) if badges else ""
        lines.append(f"{i} [{_format_ts(seg['start'])}]{tag_str} {seg['text']}")
    return "\n".join(lines)


def _strip_internal_fields(items: List[Dict]) -> List[Dict]:
    return [{k: v for k, v in h.items() if not str(k).startswith("_")} for h in items]


def _trace_entries(items: Optional[List[Dict]]) -> List[Tuple[float, float, Optional[int]]]:
    return [
        (round(float(h["start_time"]), 3), round(float(h["end_time"]), 3), h.get("score"))
        for h in (items or ())
    ]


def _raw_clip_to_trace(clip: Dict, segments: List[Dict], window: range) -> Optional[Tuple[float, float, Optional[int]]]:
    if not isinstance(clip, dict) or not segments:
        return None
    n = len(segments)
    lo_bound = max(0, int(window.start))
    hi_bound = min(n - 1, int(window.stop) - 1)
    try:
        first = int(clip["first"])
        last = int(clip["last"])
    except (KeyError, TypeError, ValueError):
        return None
    first = max(lo_bound, min(hi_bound, first))
    last = max(first, min(hi_bound, last))
    score_val = clip.get("score")
    try:
        score = max(0, min(100, int(round(float(score_val))))) if score_val is not None else None
    except (TypeError, ValueError):
        score = None
    return (round(float(segments[first]["start"]), 3), round(float(segments[last]["end"]), 3), score)


def _compute_coverage_pct(ok_windows: List[range], segments: List[Dict], duration: float) -> float:
    if not ok_windows or not segments or duration <= 0.0:
        return 0.0
    spans = sorted(
        (float(segments[w.start]["start"]), float(segments[w.stop - 1]["end"]))
        for w in ok_windows
        if w.stop > w.start
    )
    if not spans:
        return 0.0
    merged: List[List[float]] = [[spans[0][0], spans[0][1]]]
    for s_t, e_t in spans[1:]:
        if s_t <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e_t)
        else:
            merged.append([s_t, e_t])
    covered = sum(max(0.0, e_t - s_t) for s_t, e_t in merged)
    return round(min(100.0, 100.0 * covered / duration), 2)


def _global_rank_candidates(
    candidates: List[Dict],
    *,
    num_clips: int,
    content_type: str,
    clean_focus: str,
    lang_rule: str,
    llm_fn: LLMFn,
    cancel_event: Optional[threading.Event] = None,
    video_title: str = "",
    reaction_tags_by_seg: Optional[Dict[int, List[str]]] = None,
    audio_surge_segs: Optional[Set[int]] = None,
    trace_out: Optional[Dict] = None,
) -> List[Dict]:
    """Stage 2 Head-Editor ranking across all candidates reading full clip transcripts and signals."""
    if len(candidates) <= 1:
        if trace_out is not None:
            trace_out["stage2_pool"] = _trace_entries(candidates)
            trace_out["stage2_selected"] = _trace_entries(candidates)
        return candidates
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("CANCELLED_BY_USER")

    sorted_cands = sorted(candidates, key=lambda h: h["score"], reverse=True)
    pool_limit = min(40, max(24, num_clips * 4))
    pool = sorted_cands[:pool_limit]
    # Keep signal-anchored safety-net candidates visible to Stage 2 even when pool is full.
    pool_ids = {id(c) for c in pool}
    for extra in sorted_cands[pool_limit:]:
        if extra.get("_from_signal_anchor") and id(extra) not in pool_ids and len(pool) < pool_limit + 3:
            pool.append(extra)
            pool_ids.add(id(extra))
    if trace_out is not None:
        trace_out["stage2_pool"] = _trace_entries(pool)

    compact = []
    for cid, h in enumerate(pool):
        f_idx = h.get("_first_idx")
        l_idx = h.get("_last_idx")
        rx_labels: List[str] = []
        has_aud_peak = bool(h.get("_audio_peak"))
        if isinstance(f_idx, int) and isinstance(l_idx, int):
            if reaction_tags_by_seg:
                seen_rx: Set[str] = set()
                for si in range(f_idx, l_idx + 1):
                    for lbl in reaction_tags_by_seg.get(si, ()):
                        if lbl not in seen_rx:
                            seen_rx.add(lbl)
                            rx_labels.append(lbl)
            if audio_surge_segs and not has_aud_peak:
                has_aud_peak = any(si in audio_surge_segs for si in range(f_idx, l_idx + 1))

        transcript_body = h.get("_full_text") or " ... ".join(
            part for part in (h.get("_opening_text") or "", h.get("_closing_text") or "") if part
        )
        if len(transcript_body) > 1100:
            transcript_body = transcript_body[:500] + " [...] " + transcript_body[-600:]
        entry: Dict = {
            "id": cid,
            "time": f"{_format_ts(h['start_time'])}-{_format_ts(h['end_time'])}",
            "duration_s": round(h["end_time"] - h["start_time"], 1),
            "stage1_score": h["score"],
            "source": "audience_peak" if h.get("_from_signal_anchor") else "llm",
            "title": h.get("title", ""),
            "transcript": transcript_body,
        }
        if h.get("_moment_type"):
            entry["moment_type"] = h["_moment_type"]
        if h.get("_standalone") is False:
            entry["needs_context"] = True
        if h.get("_story_complete") is False:
            entry["may_cut_early"] = True
        if h.get("heat_score"):
            entry["replayed_pct"] = h["heat_score"]
        if rx_labels:
            entry["reactions"] = rx_labels[:4]
        if has_aud_peak:
            entry["audio_peak"] = True
        if h.get("_stream_signals"):
            entry["stream_signals"] = list(h["_stream_signals"])
        compact.append(entry)

    focus_rule = (
        f"- STRICT MOMENT FOCUS: Keep ONLY candidates directly relevant to: {clean_focus}. "
        "Reject off-topic candidates even if their stage1_score is high.\n"
        if clean_focus
        else ""
    )
    if any("stream_signals" in c for c in compact):
        focus_rule += (
            "- `stream_signals` mark moments the live audience reacted to (Mediashare = streamer reacting to a "
            "viewer's paid media, Donation = paid alert, Chat Spike = chat exploded). Prefer them over "
            "similar candidates without signals.\n"
        )
    video_hint = f", title: {video_title[:80]}" if video_title else ""
    prompt = GLOBAL_RANK_PROMPT.format(
        content_type=content_type,
        video_hint=video_hint,
        num_clips=num_clips,
        focus_rule=focus_rule,
        language_instruction=lang_rule,
        candidates_json=json.dumps(compact, ensure_ascii=False),
    )
    try:
        raw = llm_fn(prompt, cancel_event=cancel_event) if llm_fn is call_llm else llm_fn(prompt)
        first, last_brace = raw.find("{"), raw.rfind("}")
        if first < 0 or last_brace < first:
            fallback_res = pool[:num_clips]
            if trace_out is not None:
                trace_out["stage2_selected"] = _trace_entries(fallback_res)
            return fallback_res
        payload = json.loads(raw[first : last_brace + 1])
        selected = payload.get("selected")
        if not isinstance(selected, list) or not selected:
            fallback_res = pool[:num_clips]
            if trace_out is not None:
                trace_out["stage2_selected"] = _trace_entries(fallback_res)
            return fallback_res
        reranked: List[Dict] = []
        seen_ids: Set[int] = set()
        for item in selected:
            if not isinstance(item, dict):
                continue
            try:
                cid = int(item["id"])
            except (KeyError, TypeError, ValueError):
                continue
            if cid < 0 or cid >= len(pool) or cid in seen_ids:
                continue
            seen_ids.add(cid)
            chosen = dict(pool[cid])
            if item.get("score") is not None:
                try:
                    chosen["score"] = max(0, min(100, int(round(float(item["score"])))))
                except (TypeError, ValueError):
                    pass
            if item.get("title"):
                chosen["title"] = clean_caption(item.get("title")) or chosen["title"]
            if item.get("caption"):
                chosen["caption"] = clean_caption(item.get("caption")) or chosen["caption"]
            reranked.append(chosen)
            if len(reranked) >= num_clips:
                break
        if reranked:
            if not clean_focus and len(reranked) < num_clips:
                for cid, cand in enumerate(pool):
                    if len(reranked) >= num_clips:
                        break
                    if cid in seen_ids:
                        continue
                    cs, ce = cand["start_time"], cand["end_time"]
                    if any(cs < h["end_time"] and h["start_time"] < ce for h in reranked):
                        continue
                    reranked.append(dict(cand))
            reranked.sort(key=lambda x: x["score"], reverse=True)
            if trace_out is not None:
                trace_out["stage2_selected"] = _trace_entries(reranked)
            return reranked
    except Exception as exc:
        if str(exc) == "CANCELLED_BY_USER":
            raise
        print(f"[highlights/stage2] global rank fallback to stage 1: {exc}", flush=True)
    fallback_res = pool[:num_clips]
    if trace_out is not None:
        trace_out["stage2_selected"] = _trace_entries(fallback_res)
    return fallback_res


def _rescue_missing_highlights(
    segments: List[Dict],
    existing: List[Dict],
    *,
    target: int,
    duration: float,
    clean_focus: str,
    content_type: str,
    lang_rule: str,
    llm_fn: LLMFn,
    heatmap: Optional[List[Dict]],
    min_clip_s: float,
    max_clip_s: float,
    soft_max_s: float,
    cancel_event: Optional[threading.Event] = None,
) -> List[Dict]:
    """Post-Stage-2 rescue pass when Stage 2 / focus filtering left fewer clips than requested."""
    need = target - len(existing)
    if need <= 0 or not _has_unused_span(existing, duration, min_span_s=min_clip_s):
        return existing
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("CANCELLED_BY_USER")

    n = len(segments)
    used_ranges = [(float(h["start_time"]), float(h["end_time"])) for h in existing]

    def _overlaps_used(s_t: float, e_t: float) -> bool:
        return any(min(e_t, ue) - max(s_t, us) > 0.0 for us, ue in used_ranges)

    # Gather unused segment indices, prioritizing neighborhoods around focus keyword/stem hits
    focus_terms = _extract_focus_terms(clean_focus) if clean_focus else []
    anchor_idxs: List[int] = []
    if focus_terms:
        for i, seg in enumerate(segments):
            if _overlaps_used(float(seg["start"]), float(seg["end"])):
                continue
            low = str(seg.get("text") or "").lower()
            if any(term in low for term in focus_terms):
                if not anchor_idxs or float(seg["start"]) - float(segments[anchor_idxs[-1]]["start"]) >= 35.0:
                    anchor_idxs.append(i)

    excerpt_ranges: List[Tuple[int, int]] = []
    for a_idx in anchor_idxs[:12]:
        anchor_t = float(segments[a_idx]["start"])
        lo = a_idx
        while lo > 0 and anchor_t - float(segments[lo - 1]["start"]) <= 45.0:
            if _overlaps_used(float(segments[lo - 1]["start"]), float(segments[lo - 1]["end"])):
                break
            lo -= 1
        hi = a_idx
        while hi + 1 < n and float(segments[hi + 1]["end"]) - anchor_t <= 55.0:
            if _overlaps_used(float(segments[hi + 1]["start"]), float(segments[hi + 1]["end"])):
                break
            hi += 1
        if float(segments[hi]["end"]) - float(segments[lo]["start"]) >= min_clip_s * 0.85:
            excerpt_ranges.append((lo, hi))

    # If few or no direct keyword neighborhoods exist, add broad unused stretches across the video
    if len(excerpt_ranges) < need + 1:
        seg_cursor = 0
        while seg_cursor < n and len(excerpt_ranges) < max(6, need * 3):
            while seg_cursor < n and _overlaps_used(float(segments[seg_cursor]["start"]), float(segments[seg_cursor]["end"])):
                seg_cursor += 1
            if seg_cursor >= n:
                break
            lo = seg_cursor
            hi = lo
            while hi + 1 < n and not _overlaps_used(float(segments[hi + 1]["start"]), float(segments[hi + 1]["end"])):
                if float(segments[hi + 1]["end"]) - float(segments[lo]["start"]) > 150.0:
                    break
                hi += 1
            if float(segments[hi]["end"]) - float(segments[lo]["start"]) >= min_clip_s:
                excerpt_ranges.append((lo, hi))
            seg_cursor = hi + 1

    if not excerpt_ranges:
        return existing

    # Merge overlapping excerpt index spans and cap total prompt size cleanly
    excerpt_ranges.sort()
    merged_ex: List[Tuple[int, int]] = []
    for lo, hi in excerpt_ranges:
        if merged_ex and lo <= merged_ex[-1][1] + 2:
            merged_ex[-1] = (merged_ex[-1][0], max(merged_ex[-1][1], hi))
        else:
            merged_ex.append((lo, hi))

    lines_parts: List[str] = []
    char_budget = 0
    for lo, hi in merged_ex:
        block = _format_window_lines(segments, range(lo, hi + 1), heatmap=None, include_replayed=False)
        if char_budget + len(block) > WINDOW_CHARS and lines_parts:
            break
        lines_parts.append(block)
        char_budget += len(block)

    picked_lines = "\n".join(
        f"- {_format_ts(h['start_time'])} - {_format_ts(h['end_time'])}: {h.get('title', 'Highlight')}"
        for h in sorted(existing, key=lambda item: item["start_time"])
    ) or "(none)"

    prompt = RESCUE_PROMPT.format(
        need=need,
        target=target,
        picked=picked_lines,
        focus_text=clean_focus or "Most viral moments from this video",
        low=min_clip_s,
        high=max_clip_s,
        min_s=min_clip_s,
        soft_high=soft_max_s,
        language_instruction=lang_rule,
        lines="\n--- [EXCERPT BREAK] ---\n".join(lines_parts),
    )
    try:
        rescued_raw = call_highlight_api(prompt, llm_fn=llm_fn, cancel_event=cancel_event)
    except Exception as exc:
        if str(exc) == "CANCELLED_BY_USER":
            raise
        print(f"[highlights/rescue] skipped ({exc})", flush=True)
        return existing

    full_win = range(0, n)
    combined = list(existing)
    for rc in rescued_raw:
        hl = _to_highlight(
            rc,
            segments,
            full_win,
            duration,
            heatmap=heatmap,
            content_type=content_type,
            allow_incomplete=True,
            min_clip_s=min_clip_s,
            max_clip_s=soft_max_s,
            soft_max_s=soft_max_s,
        )
        if hl and (hl["end_time"] - hl["start_time"]) >= min_clip_s * 0.85:
            combined.append(hl)
    deduped = _drop_overlaps(combined)
    deduped.sort(key=lambda h: h["score"], reverse=True)
    return deduped[:target]


def _polish_clip_boundaries(
    highlights: List[Dict],
    segments: List[Dict],
    *,
    duration: float,
    min_clip_s: float,
    max_clip_s: float,
    soft_max_s: float,
    llm_fn: LLMFn,
    cancel_event: Optional[threading.Event] = None,
) -> List[Dict]:
    """Stage 3 Finishing Editor pass: inspect 6 segs before + 10 segs after each clip to nail exact bounds."""
    if not highlights or not segments:
        return highlights
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("CANCELLED_BY_USER")

    n = len(segments)
    blocks: List[str] = []
    indexed_bounds: List[Tuple[int, int]] = []
    peak_idxs: List[Optional[int]] = []
    for cid, h in enumerate(highlights):
        orig_first = h.get("_first_idx")
        orig_last = h.get("_last_idx")
        if orig_first is None or orig_last is None:
            # Recover approximate segment indices from start_time/end_time if missing
            s_t = float(h["start_time"])
            e_t = float(h["end_time"])
            orig_first = min(range(n), key=lambda i: abs(float(segments[i]["start"]) - s_t))
            orig_last = min(range(n), key=lambda i: abs(float(segments[i]["end"]) - e_t))
        orig_first = max(0, min(n - 1, int(orig_first)))
        orig_last = max(orig_first, min(n - 1, int(orig_last)))
        indexed_bounds.append((orig_first, orig_last))

        pk_val = h.get("_peak_idx")
        pk_resolved: Optional[int] = None
        if pk_val is not None:
            try:
                pk_c = int(pk_val)
                if orig_first <= pk_c <= orig_last:
                    pk_resolved = pk_c
            except (TypeError, ValueError):
                pass
        if pk_resolved is None and h.get("peak_time") is not None:
            pt = float(h["peak_time"])
            pk_resolved = min(
                range(orig_first, orig_last + 1),
                key=lambda i: abs(0.5 * (float(segments[i]["start"]) + float(segments[i]["end"])) - pt),
            )
        peak_idxs.append(pk_resolved)

        ctx_lo = max(0, orig_first - 6)
        ctx_hi = min(n - 1, orig_last + 10)
        lines: List[str] = [
            f"=== CLIP id={cid} (current first={orig_first}, last={orig_last}, dur={h['end_time'] - h['start_time']:.1f}s) ==="
        ]
        if ctx_lo < orig_first:
            lines.append("[BEFORE]")
            for i in range(ctx_lo, orig_first):
                lines.append(f"{i} [{_format_ts(segments[i]['start'])}] {segments[i]['text']}")
        lines.append("[CLIP]")
        for i in range(orig_first, orig_last + 1):
            peak_tag = " <-- PEAK" if pk_resolved is not None and i == pk_resolved else ""
            lines.append(f"{i} [{_format_ts(segments[i]['start'])}] {segments[i]['text']}{peak_tag}")
        if orig_last < ctx_hi:
            lines.append("[AFTER]")
            for i in range(orig_last + 1, ctx_hi + 1):
                lines.append(f"{i} [{_format_ts(segments[i]['start'])}] {segments[i]['text']}")
        blocks.append("\n".join(lines))

    prompt = BOUNDARY_POLISH_PROMPT.format(
        num_clips=len(highlights),
        low=min_clip_s,
        high=max_clip_s,
        min_s=min_clip_s,
        soft_high=soft_max_s,
        blocks="\n\n".join(blocks),
    )
    try:
        raw = llm_fn(prompt, cancel_event=cancel_event) if llm_fn is call_llm else llm_fn(prompt)
        b0, b1 = raw.find("{"), raw.rfind("}")
        if b0 < 0 or b1 < b0:
            return highlights
        payload = json.loads(raw[b0 : b1 + 1])
        polished_items = payload.get("polished")
        if not isinstance(polished_items, list):
            return highlights
    except Exception as exc:
        if str(exc) == "CANCELLED_BY_USER":
            raise
        print(f"[highlights/stage3] boundary polish fallback to stage 2 ({exc})", flush=True)
        return highlights

    updates: Dict[int, Tuple[int, int]] = {}
    for item in polished_items:
        if not isinstance(item, dict):
            continue
        try:
            cid = int(item["id"])
            nf = int(item["first"])
            nl = int(item["last"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0 <= cid < len(highlights):
            orig_f, orig_l = indexed_bounds[cid]
            nf = max(max(0, orig_f - 6), min(min(n - 1, orig_l), nf))
            nl = max(nf, min(min(n - 1, orig_l + 10), nl))
            updates[cid] = (nf, nl)

    if not updates:
        return highlights

    polished_out = [dict(h) for h in highlights]
    for cid, (nf, nl) in updates.items():
        orig_f, orig_l = indexed_bounds[cid]
        pk = peak_idxs[cid]
        if pk is not None:
            if nf > pk:
                print(f"[highlights/stage3] clip {cid} polish tried to drop peak {pk} at start; keeping first={pk}", flush=True)
                nf = pk
            min_nl = min(pk + 1, max(orig_l, nl))
            if nl < min_nl:
                print(f"[highlights/stage3] clip {cid} polish tried to drop peak {pk} at end; keeping last={min_nl}", flush=True)
                nl = min_nl
        # Run linguistic safety net so Stage 3 never introduces a hanging ending or exceeds soft_max_s
        rf, rl = refine_clip_segment_bounds(
            segments,
            nf,
            nl,
            min_s=min_clip_s,
            target_max_s=max_clip_s,
            soft_max_s=soft_max_s,
            window_start=0,
            window_stop=n,
            peak_idx=pk,
        )
        if pk is not None and not (rf <= pk <= rl):
            print(
                f"[highlights/stage3] clip {cid} peak_idx={pk} fell outside refined [{rf}, {rl}]; skipping polish",
                flush=True,
            )
            continue
        new_start = max(0.0, float(segments[rf]["start"]) - LEAD_IN)
        if rf > 0 and float(segments[rf - 1]["end"]) <= float(segments[rf]["start"]):
            new_start = max(new_start, float(segments[rf - 1]["end"]))
        new_end = float(segments[rl]["end"]) + TAIL_OUT
        if rl + 1 < n and float(segments[rl + 1]["start"]) >= float(segments[rl]["end"]):
            new_end = min(new_end, float(segments[rl + 1]["start"]))
        if duration:
            new_end = min(new_end, duration)
        if new_end - new_start < min_clip_s * 0.75 or new_end - new_start > soft_max_s + 1.5:
            continue
        # Reject edit if it would overlap any other selected clip
        collides = any(
            oid != cid
            and min(new_end, float(polished_out[oid]["end_time"]))
            - max(new_start, float(polished_out[oid]["start_time"]))
            > 0.0
            for oid in range(len(polished_out))
        )
        if collides:
            continue
        polished_out[cid]["start_time"] = round(new_start, 2)
        polished_out[cid]["end_time"] = round(new_end, 2)
        polished_out[cid]["_first_idx"] = rf
        polished_out[cid]["_last_idx"] = rl
        old_peak = float(polished_out[cid].get("peak_time") or new_start)
        if not (new_start <= old_peak <= new_end):
            print(
                f"[highlights/stage3] clip {cid} peak_time={old_peak:.2f}s fell outside "
                f"[{new_start:.2f}, {new_end:.2f}]; recomputing",
                flush=True,
            )
            if pk is not None and rf <= pk <= rl:
                polished_out[cid]["peak_time"] = round(
                    max(new_start, min(max(new_start, new_end - 5.0), float(segments[pk]["start"]))),
                    2,
                )
            else:
                polished_out[cid]["peak_time"] = round(
                    max(new_start, min(max(new_start, new_end - 5.0), new_start + (new_end - new_start) * 0.62)),
                    2,
                )
        if pk is not None and rf <= pk <= rl:
            polished_out[cid]["_peak_idx"] = pk
        else:
            pt_cur = float(polished_out[cid]["peak_time"])
            polished_out[cid]["_peak_idx"] = min(
                range(rf, rl + 1),
                key=lambda i: abs(0.5 * (float(segments[i]["start"]) + float(segments[i]["end"])) - pt_cur),
            )
    return polished_out


def _get_compile_highlights(
    segments: List[Dict],
    windows: List[range],
    duration: float,
    lang_rule: str,
    llm_fn: LLMFn,
    heatmap: Optional[List[Dict]],
    focus_prompt: Optional[str],
    cancel_event: Optional[threading.Event],
) -> List[Dict]:
    """Gather tight 2-14s snippets matching focus_prompt and combine chronologically."""
    clean_focus = " ".join(str(focus_prompt or "").split())[:240]
    focus_hint = f" ({clean_focus})" if clean_focus else ""
    max_per_win = max(4, min(10, 12 // max(1, len(windows)) + 2))
    snips: List[Dict] = []
    titles: List[str] = []
    err: Optional[Exception] = None

    for window in windows:
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("CANCELLED_BY_USER")
        prompt = COMPILE_PROMPT.format(
            focus_hint=focus_hint,
            max_per_win=max_per_win,
            language_instruction=lang_rule,
            lines=_format_window_lines(segments, window, heatmap=heatmap),
        )
        try:
            raw = llm_fn(prompt, cancel_event=cancel_event) if llm_fn is call_llm else llm_fn(prompt)
            first, last_brace = raw.find("{"), raw.rfind("}")
            payload = json.loads(raw[first : last_brace + 1]) if first >= 0 and last_brace >= first else {}
            if isinstance(payload.get("title"), str) and payload["title"].strip():
                titles.append(clean_caption(payload["title"]) or payload["title"].strip())
            clips = payload.get("clips") or []
        except Exception as exc:
            if str(exc) == "CANCELLED_BY_USER":
                raise
            err = exc
            continue

        for c in clips:
            if not isinstance(c, dict):
                continue
            try:
                a, b = int(c["first"]), int(c["last"])
            except (KeyError, TypeError, ValueError):
                continue
            a, b = max(a, window.start), min(b, window.stop - 1)
            if a > b:
                continue
            while b > a and segments[b]["end"] - segments[a]["start"] > 14.0:
                b -= 1
            s = max(0.0, segments[a]["start"] - 0.15)
            e = min(duration, segments[b]["end"] + 0.25)
            if e - s < 1.8:
                continue
            try:
                sc = max(0, min(100, int(round(float(c.get("score", 70))))))
            except (TypeError, ValueError):
                sc = 70
            hv = _heatmap_max(heatmap, s, e)
            blended = min(100, int(round(sc * 0.85 + hv * 100.0 * 0.15))) if hv >= 0.55 else sc
            note = clean_caption(c.get("caption")) or segments[a]["text"][:60]
            snips.append({"start": round(s, 2), "end": round(e, 2), "score": blended, "heat": hv, "note": note})

    if not snips and err:
        raise RuntimeError(f"The AI model could not build compilation clips: {err}") from err
    if not snips:
        return []

    snips.sort(key=lambda x: x["score"], reverse=True)
    picked: List[Dict] = []
    acc = 0.0
    for sp in snips:
        if any(not (sp["end"] <= o["start"] or sp["start"] >= o["end"]) for o in picked):
            continue
        picked.append(sp)
        acc += sp["end"] - sp["start"]
        if len(picked) >= 12 or acc >= 55.0:
            break
    picked.sort(key=lambda x: x["start"])
    merged: List[Dict] = []
    for sp in picked:
        if merged and sp["start"] - merged[-1]["end"] < 1.2 and sp["end"] - merged[-1]["start"] <= 16.0:
            merged[-1]["end"] = sp["end"]
            merged[-1]["score"] = max(merged[-1]["score"], sp["score"])
            merged[-1]["heat"] = max(merged[-1]["heat"], sp["heat"])
        else:
            merged.append(dict(sp))

    avg_sc = int(round(sum(x["score"] for x in merged) / len(merged)))
    best_p = max(merged, key=lambda x: (x["heat"], x["score"]))
    title = titles[0] if titles else (clean_focus[:56] if clean_focus else "Compilation Highlight")
    return [{
        "start_time": merged[0]["start"],
        "end_time": merged[-1]["end"],
        "peak_time": best_p["start"],
        "score": avg_sc,
        "title": title,
        "caption": f"{len(merged)} segments ({round(acc)}s)",
        "segments": [{"start": x["start"], "end": x["end"], "note": x["note"]} for x in merged],
        "is_compilation": True,
    }]


def get_highlights(
    transcript: Dict,
    num_clips: int = 3,
    llm_fn: Optional[LLMFn] = None,
    clip_language: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
    heatmap: Optional[List[Dict]] = None,
    focus_prompt: Optional[str] = None,
    compile_mode: bool = False,
    media_path: Optional[str] = None,
    zero_api: Optional[bool] = None,
    min_clip_s: Optional[float] = None,
    max_clip_s: Optional[float] = None,
    polish_boundaries: bool = False,
    video_title: Optional[str] = None,
    video_channel: Optional[str] = None,
    chapters: Optional[List[Dict]] = None,
    trace: Optional[Dict] = None,
    stage1_cache_dir: Optional[str] = None,
    failed_window_retry_delay_s: Optional[float] = None,
    signals: Optional[StreamSignals] = None,
) -> Dict:
    """Return {"highlights": [...]} sorted by score, using LLM or Zero-API local scoring."""
    if signals is not None and not signals.has_any():
        signals = None
    resolved_llm_fn = llm_fn or call_llm
    lang_code = normalize_clip_language(clip_language) or cfg_clip_language()
    lang_rule = clip_language_instruction(lang_code)
    segments = [
        {"start": float(s["start"]), "end": float(s["end"]), "text": str(s.get("text", "")).strip()}
        for s in transcript.get("segments", [])
        if str(s.get("text", "")).strip()
    ]
    if not segments:
        if trace is not None:
            trace.update({
                "windows": [],
                "windows_total": 0,
                "windows_failed": 0,
                "coverage_pct": 0.0,
                "content_type": None,
                "duration": 0.0,
                "transcript_provider": transcript.get("provider"),
                "audio_signal": "none",
                "heatmap_present": bool(heatmap),
                "reactions_count": len(transcript.get("reactions") or []),
            })
        return {"highlights": []}
    duration = float(transcript.get("duration") or segments[-1]["end"])
    topic_bounds = segment_topics_texttiling(segments)
    topic_bound_set = set(topic_bounds)
    content_type = detect_content_type(segments, duration, heatmap=heatmap, topic_boundaries=topic_bounds)

    # Compute optional local acoustic signals once if media file is already available (0 extra downloads)
    audio_signals: Optional[Tuple[List[float], List[float], List[float]]] = None
    if media_path and os.path.isfile(media_path):
        audio_signals = compute_audio_signals(media_path, duration)
    has_audio_sig = bool(
        audio_signals is not None
        and (any(v > 0.0 for v in audio_signals[0]) or any(v > 0.0 for v in audio_signals[2]))
    )
    common_trace_meta: Dict = {
        "windows": [],
        "windows_total": 0,
        "windows_failed": 0,
        "coverage_pct": 0.0,
        "content_type": content_type,
        "duration": round(duration, 3),
        "transcript_provider": transcript.get("provider"),
        "audio_signal": "full" if has_audio_sig else "none",
        "heatmap_present": bool(heatmap),
        "reactions_count": len(transcript.get("reactions") or []),
    }
    if trace is not None:
        trace.update(common_trace_meta)

    # Resolve target clip duration window (+8s soft grace for finishing sentences/punchlines cleanly)
    explicit_bounds = min_clip_s is not None or max_clip_s is not None
    if explicit_bounds:
        req_min = float(min_clip_s if min_clip_s is not None else DEFAULT_AUTO_MIN_CLIP_SECONDS)
        req_max = float(max_clip_s if max_clip_s is not None else DEFAULT_AUTO_MAX_CLIP_SECONDS)
        eff_min_s = min(req_min, max(12.0, duration * 0.70)) if duration > 0 else req_min
        eff_max_s = max(eff_min_s + 5.0, req_max)
        eff_soft_max_s = min(98.0, eff_max_s + SOFT_GRACE_SECONDS)
    else:
        eff_min_s = MIN_CLIP_SECONDS
        eff_max_s = MAX_CLIP_SECONDS
        eff_soft_max_s = SOFT_MAX_CLIP_SECONDS

    # Use local Zero-API engine when explicitly requested, configured as LLM_PROVIDER=local, or when no API key is set
    use_zero_api = bool(zero_api) or (
        zero_api is None and resolved_llm_fn is call_llm and (llm_provider() == "local" or not _has_llm_credentials())
    )
    if use_zero_api:
        local_min_s = eff_min_s if explicit_bounds else DEFAULT_AUTO_MIN_CLIP_SECONDS
        local_max_s = eff_max_s if explicit_bounds else DEFAULT_AUTO_MAX_CLIP_SECONDS
        print(
            f"[highlights/zero-api] Scoring highlights locally (type={content_type}, "
            f"target={local_min_s:.0f}-{local_max_s:.0f}s, topics={len(topic_bounds)})",
            flush=True,
        )
        local_picks = score_segments_locally(
            segments,
            duration=duration,
            num_clips=num_clips,
            min_clip_s=local_min_s,
            max_clip_s=local_max_s,
            heatmap=heatmap,
            media_path=media_path,
            focus_prompt=focus_prompt,
            compile_mode=compile_mode,
            clip_language=lang_code,
            reactions=transcript.get("reactions"),
            chapters=chapters,
            audio_signals=audio_signals,
            trace=trace,
            signals=signals,
        )
        if trace is not None:
            trace["coverage_pct"] = 100.0
        return {
            "highlights": local_picks,
            "mode": "zero_api",
            "content_type": content_type,
            "windows_total": 0,
            "windows_failed": 0,
            "coverage_pct": 100.0,
        }

    windows = _windows(segments)
    if compile_mode:
        compiled = _get_compile_highlights(
            segments, windows, duration, lang_rule, resolved_llm_fn, heatmap, focus_prompt, cancel_event
        )
        return {
            "highlights": compiled,
            "mode": "compile",
            "content_type": content_type,
            "windows_total": len(windows),
            "windows_failed": 0,
            "coverage_pct": 100.0,
        }

    target = min(num_clips, max(1, int(duration // max(12.0, eff_min_s))))
    wanted = min(48, max(num_clips * 3 + 2, math.ceil(duration / 75.0), 8))
    clean_focus = " ".join(str(focus_prompt or "").split())[:240]
    focus_instruction = f"- MUST focus specifically on moments matching: {clean_focus}\n" if clean_focus else ""
    strategy_rule = _strategy_instruction(content_type)
    if signals is not None:
        strategy_rule += SIGNAL_PROMPT_RULE
    include_replayed = bool(heatmap) and content_type != "listicle"
    enriched_heatmap = compute_heatmap_prominence(heatmap) if include_replayed else []
    prompt_low = eff_min_s if explicit_bounds else (SOFT_MIN_CLIP_SECONDS if duration >= 28.0 else MIN_CLIP_SECONDS)
    prompt_high = eff_max_s if explicit_bounds else DEFAULT_AUTO_MAX_CLIP_SECONDS
    prompt_soft_high = eff_soft_max_s

    # Map chapters, reaction markers, and vocal audio surges to segment indexes for LLM cues
    seg_starts = [float(s["start"]) for s in segments]
    n_segs = len(segments)
    chapter_starts: Dict[int, str] = {}
    if chapters:
        for ch in chapters:
            cs = float(ch.get("start", 0.0))
            ct = " ".join(str(ch.get("title") or "").split()).strip()[:80]
            if ct and cs >= 1.0 and n_segs > 0:
                idx = max(0, min(n_segs - 1, bisect.bisect_right(seg_starts, cs) - 1))
                chapter_starts.setdefault(idx, ct)

    reaction_tags_by_seg: Dict[int, List[str]] = {}
    rx_events = _collect_reaction_events(segments, transcript.get("reactions"))
    if rx_events and n_segs > 0:
        for ts, kind, _w in rx_events:
            lbl = _REACTION_LABELS.get(kind)
            if not lbl:
                continue
            si = max(0, min(n_segs - 1, bisect.bisect_right(seg_starts, ts) - 1))
            if ts <= float(segments[si]["end"]) + 1.5:
                bucket = reaction_tags_by_seg.setdefault(si, [])
                if lbl not in bucket:
                    bucket.append(lbl)

    audio_surge_segs: Set[int] = set()
    if audio_signals is not None:
        loud, excite, burst = audio_signals
        if any(v > 0.0 for v in loud) or any(v > 0.0 for v in burst):
            n_aud = min(len(loud), len(excite), len(burst))
            scored_aud: List[Tuple[float, int]] = []
            for si, seg in enumerate(segments):
                lo = max(0, int(math.floor(float(seg["start"]))))
                hi = min(n_aud, max(lo + 1, int(math.ceil(float(seg["end"])))))
                if lo >= hi:
                    continue
                peak_combo = max(0.50 * loud[k] + 0.25 * excite[k] + 0.25 * burst[k] for k in range(lo, hi))
                peak_burst = max(burst[k] for k in range(lo, hi))
                if peak_combo >= 0.65 or peak_burst >= 0.72:
                    scored_aud.append((max(peak_combo, peak_burst), si))
            scored_aud.sort(reverse=True)
            for _sc, si in scored_aud[: max(6, int(n_segs * 0.08))]:
                audio_surge_segs.add(si)

    context_lines: List[str] = []
    clean_vtitle = " ".join(str(video_title or "").split()).strip()[:120]
    clean_vchan = " ".join(str(video_channel or "").split()).strip()[:80]
    if clean_vtitle or clean_vchan:
        meta_parts = []
        if clean_vtitle:
            meta_parts.append(f"Title: {clean_vtitle}")
        if clean_vchan:
            meta_parts.append(f"Channel: {clean_vchan}")
        meta_parts.append(f"Content type: {content_type}")
        context_lines.append("Video context: " + " | ".join(meta_parts))
    if chapters:
        chap_summary = ", ".join(
            f"{_format_ts(float(c.get('start', 0.0)))} {str(c.get('title') or '')[:35]}"
            for c in chapters[:15]
        )
        if chap_summary:
            context_lines.append(f"Chapters: {chap_summary}")
    context_header = ("\n".join(context_lines) + "\n") if context_lines else ""

    eff_stage1_cache_dir = _resolve_stage1_cache_dir(stage1_cache_dir, resolved_llm_fn)

    def _get_resolved_meta() -> Dict:
        get_meta_fn = getattr(resolved_llm_fn, "get_last_call_meta", None)
        if callable(get_meta_fn):
            return get_meta_fn() or {}
        if resolved_llm_fn is call_llm:
            return get_last_llm_meta()
        return {}

    def _reset_resolved_meta() -> None:
        if resolved_llm_fn is call_llm:
            reset_last_llm_meta()

    usage_totals: Dict = {
        "input_tokens": 0,
        "output_tokens": 0,
        "thoughts_tokens": 0,
        "cached_read_tokens": 0,
        "cached_write_tokens": 0,
        "total_tokens": 0,
        "calls": 0,
        "model_used": "",
    }
    _usage_keys = (
        "input_tokens",
        "output_tokens",
        "thoughts_tokens",
        "cached_read_tokens",
        "cached_write_tokens",
        "total_tokens",
    )

    def _record_usage(meta: Optional[Dict]) -> None:
        if not isinstance(meta, dict):
            return
        saw_tokens = False
        for k in _usage_keys:
            val = meta.get(k)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                usage_totals[k] += int(val)
                saw_tokens = True
        if saw_tokens:
            usage_totals["calls"] += 1
        model_val = str(meta.get("model_used") or "").strip()
        if model_val:
            usage_totals["model_used"] = model_val

    def _run_stage1_window(win_idx: int, window: range):
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("CANCELLED_BY_USER")
        span = segments[window.stop - 1]["end"] - segments[window.start]["start"]
        count = wanted if len(windows) == 1 else min(48, max(6, math.ceil(span / 90.0)))
        max_fit = max(1, int(span // max(15.0, eff_min_s)))
        min_count = min(count, max_fit, max(4, math.ceil(count * 0.6)))
        lines = _format_window_lines(
            segments,
            window,
            heatmap=enriched_heatmap if include_replayed else None,
            include_replayed=include_replayed,
            content_type=content_type,
            topic_boundaries=topic_bound_set if content_type != "gaming" else None,
            chapter_starts=chapter_starts or None,
            reaction_tags_by_seg=reaction_tags_by_seg or None,
            audio_surge_segs=audio_surge_segs or None,
            signals=signals,
        )
        replay_legend = (
            "- `[REPLAYED XX%]`: Most Replayed viewer spike on YouTube\n"
            if include_replayed
            else ""
        )
        prompt = PROMPT.format(
            replay_legend=replay_legend,
            min_count=min_count,
            count=count,
            low=prompt_low,
            high=prompt_high,
            min_s=eff_min_s,
            soft_high=prompt_soft_high,
            strategy_instruction=strategy_rule,
            focus_instruction=focus_instruction,
            language_instruction=lang_rule,
            context_header=context_header,
            lines=lines,
        )
        cache_key = hashlib.sha256(prompt.encode("utf-8")).hexdigest() if eff_stage1_cache_dir else ""
        cached = _read_stage1_cache(eff_stage1_cache_dir, cache_key) if cache_key else None
        if cached is not None:
            clips, call_meta = cached
        else:
            clips, raw_text = _call_highlight_api_with_raw(
                prompt, llm_fn=resolved_llm_fn, cancel_event=cancel_event
            )
            call_meta = _get_resolved_meta()
            if cache_key:
                _write_stage1_cache(eff_stage1_cache_dir, cache_key, raw_text, call_meta)
        raw_trace: List[Tuple[float, float, Optional[int]]] = []
        if trace is not None:
            for c in clips:
                rt = _raw_clip_to_trace(c, segments, window)
                if rt is not None:
                    raw_trace.append(rt)
        hits = [
            h
            for h in (
                _to_highlight(
                    c, segments, window, duration, heatmap=heatmap, content_type=content_type,
                    min_clip_s=eff_min_s, max_clip_s=eff_max_s, soft_max_s=eff_soft_max_s,
                )
                for c in clips
            )
            if h
        ]
        return win_idx, window, hits, raw_trace, call_meta

    found: List[Dict] = []
    succeeded_windows: List[range] = []
    stage1_raw_trace: List[Tuple[float, float, Optional[int]]] = []
    win_trace_by_idx: Dict[int, Dict] = {}
    error: Optional[Exception] = None

    def _win_bounds(w: range) -> List[float]:
        if not segments or w.stop <= w.start:
            return [0.0, 0.0]
        return [round(float(segments[w.start]["start"]), 2), round(float(segments[w.stop - 1]["end"]), 2)]

    def _record_ok_win(wi_num: int, w_obj: range, raw_t: List, meta: Dict) -> None:
        if trace is None:
            return
        rng = _win_bounds(w_obj)
        win_trace_by_idx[wi_num] = {
            "range": rng,
            "span_s": round(max(0.0, rng[1] - rng[0]), 2),
            "status": "ok",
            "error": None,
            "n_clips": len(raw_t),
            "model_used": meta.get("model_used"),
            "finish_reason": meta.get("finish_reason"),
            "output_tokens": meta.get("output_tokens"),
            "thoughts_tokens": meta.get("thoughts_tokens"),
        }

    def _record_err_win(wi_num: int, w_obj: range, err_exc: Exception) -> None:
        if trace is None:
            return
        rng = _win_bounds(w_obj)
        err_meta = _get_resolved_meta()
        win_trace_by_idx[wi_num] = {
            "range": rng,
            "span_s": round(max(0.0, rng[1] - rng[0]), 2),
            "status": "failed",
            "error": str(err_exc),
            "n_clips": 0,
            "model_used": err_meta.get("model_used"),
            "finish_reason": err_meta.get("finish_reason"),
            "output_tokens": err_meta.get("output_tokens"),
            "thoughts_tokens": err_meta.get("thoughts_tokens"),
        }

    win_results: Dict[int, tuple] = {}
    failed_indices: List[int] = []
    max_workers = min(llm_concurrency(), len(windows)) if len(windows) > 1 else 1
    if max_workers <= 1:
        for wi, window in enumerate(windows):
            try:
                win_results[wi] = _run_stage1_window(wi, window)
            except RuntimeError as e:
                if str(e) == "CANCELLED_BY_USER":
                    raise
                error = e
                failed_indices.append(wi)
                _record_err_win(wi, window, e)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(_run_stage1_window, wi, w): wi for wi, w in enumerate(windows)}
            for fut in concurrent.futures.as_completed(futures):
                wi = futures[fut]
                try:
                    win_results[wi] = fut.result()
                except RuntimeError as e:
                    if str(e) == "CANCELLED_BY_USER":
                        raise
                    error = e
                    failed_indices.append(wi)
                    _record_err_win(wi, windows[wi], e)

    remaining_failed: List[int] = []
    if failed_indices:
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("CANCELLED_BY_USER")
        if failed_window_retry_delay_s is not None:
            retry_delay_s = max(0.0, float(failed_window_retry_delay_s))
        else:
            try:
                retry_delay_s = max(0.0, float(os.getenv("LUNA_FAILED_WINDOW_RETRY_DELAY_S", "60.0")))
            except ValueError:
                retry_delay_s = 60.0
        print(
            f"[highlights/stage1] {len(failed_indices)}/{len(windows)} window(s) failed; "
            f"retrying failed windows once after {retry_delay_s:.0f}s...",
            flush=True,
        )
        _sleep_cancelable(retry_delay_s, cancel_event)
        for wi in sorted(failed_indices):
            try:
                win_results[wi] = _run_stage1_window(wi, windows[wi])
            except RuntimeError as e:
                if str(e) == "CANCELLED_BY_USER":
                    raise
                error = e
                remaining_failed.append(wi)
                _record_err_win(wi, windows[wi], e)

    for wi in sorted(win_results.keys()):
        _, w_obj, hits, raw_t, cmeta = win_results[wi]
        succeeded_windows.append(w_obj)
        found.extend(hits)
        stage1_raw_trace.extend(raw_t)
        _record_ok_win(wi, w_obj, raw_t, cmeta)
        _record_usage(cmeta)

    windows_total = len(windows)
    windows_failed = len(remaining_failed)
    coverage_pct = _compute_coverage_pct(succeeded_windows, segments, duration)

    if trace is not None:
        win_list = [win_trace_by_idx[i] for i in sorted(win_trace_by_idx.keys())]
        trace["windows"] = win_list
        trace["windows_total"] = windows_total
        trace["windows_failed"] = windows_failed
        trace["coverage_pct"] = coverage_pct
        trace["stage1_raw"] = stage1_raw_trace
        trace["after_flag_filter"] = _trace_entries(found)
        trace["stage2_pool"] = []
        trace["stage2_selected"] = []

    if not found and error:
        raise error
    highlights = _drop_overlaps(found)

    # Top up once if the model returned fewer non-overlapping clips than requested
    # and the transcript still has at least one unused stretch >= eff_min_s.
    if 0 < len(highlights) < target and succeeded_windows and _has_unused_span(highlights, duration, min_span_s=eff_min_s):
        for window in succeeded_windows:
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("CANCELLED_BY_USER")
            missing = target - len(highlights)
            if missing <= 0:
                break
            picked_lines = "\n".join(
                f"- {_format_ts(h['start_time'])} - {_format_ts(h['end_time'])}: {h.get('title', 'Highlight')}"
                for h in sorted(highlights, key=lambda item: item["start_time"])
            )
            topup_prompt = TOPUP_PROMPT.format(
                have=len(highlights),
                need=missing,
                ask=min(12, missing + 2),
                picked=picked_lines,
                low=prompt_low,
                high=prompt_high,
                soft_high=prompt_soft_high,
                strategy_instruction=strategy_rule,
                focus_instruction=focus_instruction,
                language_instruction=lang_rule,
                lines=_format_window_lines(
                    segments,
                    window,
                    heatmap=enriched_heatmap if include_replayed else None,
                    include_replayed=include_replayed,
                    content_type=content_type,
                    topic_boundaries=topic_bound_set if content_type != "gaming" else None,
                    chapter_starts=chapter_starts or None,
                    reaction_tags_by_seg=reaction_tags_by_seg or None,
                    audio_surge_segs=audio_surge_segs or None,
                    signals=signals,
                ),
            )
            try:
                _reset_resolved_meta()
                extra_clips = call_highlight_api(topup_prompt, llm_fn=resolved_llm_fn, cancel_event=cancel_event)
                _record_usage(_get_resolved_meta())
            except RuntimeError as e:
                if str(e) == "CANCELLED_BY_USER":
                    raise
                continue
            found += [
                h
                for h in (
                    _to_highlight(
                        c, segments, window, duration, heatmap=heatmap, content_type=content_type,
                        min_clip_s=eff_min_s, max_clip_s=eff_max_s, soft_max_s=eff_soft_max_s,
                    )
                    for c in extra_clips
                )
                if h
            ]
            highlights = _drop_overlaps(found)

    if trace is not None:
        trace["after_drop_overlaps"] = _trace_entries(highlights)

    # Hybrid Signal-Anchored Safety Net (0 extra LLM calls):
    # inject top uncovered Most Replayed / Reaction spikes into Stage 2 so missed viral moments compete fairly.
    if not clean_focus and polish_boundaries and len(segments) >= 8 and (heatmap or transcript.get("reactions")):
        safety_cands = build_signal_anchor_candidates(
            segments,
            duration,
            highlights,
            heatmap=heatmap,
            reactions=transcript.get("reactions"),
            min_clip_s=eff_min_s,
            max_clip_s=eff_max_s,
            limit=3,
        )
        if safety_cands:
            highlights.extend(safety_cands)

    if signals is not None:
        for h in highlights:
            labels = signals.window_labels(h["start_time"], h["end_time"])
            if labels:
                h["_stream_signals"] = labels

    # Stage 2 Global Head-Editor Ranking: read full clip transcripts and real audience signals
    if (
        len(highlights) > num_clips
        or (clean_focus and len(highlights) >= 2)
        or (polish_boundaries and len(highlights) >= 2 and any(h.get("_from_signal_anchor") for h in highlights))
    ):
        _reset_resolved_meta()
        highlights = _global_rank_candidates(
            highlights,
            num_clips=num_clips,
            content_type=content_type,
            clean_focus=clean_focus,
            lang_rule=lang_rule,
            llm_fn=resolved_llm_fn,
            cancel_event=cancel_event,
            video_title=clean_vtitle,
            reaction_tags_by_seg=reaction_tags_by_seg or None,
            audio_surge_segs=audio_surge_segs or None,
            trace_out=trace,
        )
        _record_usage(_get_resolved_meta())

    # Post-Stage-2 Focused Rescue Pass: if Stage 2 / focus filtering left too few clips (e.g. Gemini-A2 1 clip),
    # scan unused focused excerpts across the whole transcript so the user gets full non-overlapping clips.
    if polish_boundaries and 0 < len(highlights) < target and _has_unused_span(highlights, duration, min_span_s=eff_min_s):
        _reset_resolved_meta()
        highlights = _rescue_missing_highlights(
            segments,
            highlights,
            target=target,
            duration=duration,
            clean_focus=clean_focus,
            content_type=content_type,
            lang_rule=lang_rule,
            llm_fn=resolved_llm_fn,
            heatmap=heatmap,
            min_clip_s=eff_min_s,
            max_clip_s=eff_max_s,
            soft_max_s=eff_soft_max_s,
            cancel_event=cancel_event,
        )
        _record_usage(_get_resolved_meta())

    # Stage 3 Dedicated Boundary Polish: 1 compact finishing pass inspecting 6 segs before + 10 segs after each clip
    if polish_boundaries and highlights:
        _reset_resolved_meta()
        highlights = _polish_clip_boundaries(
            highlights,
            segments,
            duration=duration,
            min_clip_s=eff_min_s,
            max_clip_s=eff_max_s,
            soft_max_s=eff_soft_max_s,
            llm_fn=resolved_llm_fn,
            cancel_event=cancel_event,
        )
        _record_usage(_get_resolved_meta())

    if signals is not None and highlights:
        highlights = _anchor_to_stream_events(highlights, segments, signals, soft_max_s=eff_soft_max_s)

    clean_highlights = _strip_internal_fields(highlights)
    if trace is not None:
        trace["final"] = _trace_entries(clean_highlights)
    if usage_totals["total_tokens"] == 0 and (usage_totals["input_tokens"] or usage_totals["output_tokens"]):
        usage_totals["total_tokens"] = usage_totals["input_tokens"] + usage_totals["output_tokens"]
    token_usage = usage_totals if usage_totals["calls"] > 0 else None
    print(
        f"[highlights] {len(clean_highlights)} clips from {len(windows)} window(s), "
        f"type={content_type}, target={eff_min_s:.0f}-{eff_max_s:.0f}s, {duration:.0f}s",
        flush=True,
    )
    return {
        "highlights": clean_highlights,
        "content_type": content_type,
        "windows_total": windows_total,
        "windows_failed": windows_failed,
        "coverage_pct": coverage_pct,
        "token_usage": token_usage,
    }
