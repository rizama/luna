# Copyright (C) 2026 Miqdad
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# This file is part of Luna. See LICENSE and NOTICE at the repository root.

"""Livestream signals that a transcript alone cannot show.

Many viral stream clips are the streamer reacting to something a viewer paid
for: a mediashare video, a TTS donation, a superchat. The transcript only holds
what was said, so the clip ranker could not see those moments. This module
builds a per-second timeline from independent sources:

  1. Chat replay (YouTube ``live_chat`` via yt-dlp, Kick chat history):
     message-rate spikes, laugh/emote bursts, paid messages, and donation bots.
  2. Mediashare / donation overlays: OCR on sampled frames (optional RapidOCR),
     plus donation phrases the streamer or a TTS voice says out loud.

The result tags transcript lines for the LLM (``[MEDIASHARE ...]``,
``[CHAT x3]``) and gives the zero-API scorer one extra score.
Every source is optional: a missing one just contributes nothing.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import time
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# Viewers react in chat a few seconds after the moment they saw.
CHAT_LAG_MIN_S = 2.0
CHAT_LAG_MAX_S = 15.0
# Chat this many times its local normal level counts as a spike.
CHAT_SPIKE_RATIO = 2.2
# A mediashare/donation is a setup: start the clip this long before it appears.
MEDIASHARE_LEAD_IN_S = 2.5
# How far before a clip start a mediashare may begin and still be pulled in.
MEDIASHARE_PULL_BACK_S = 25.0
MAX_TAG_TEXT = 60

# --------------------------------------------------------------------------- #
# Text patterns
# --------------------------------------------------------------------------- #

_DONATION_PLATFORM_RE = re.compile(
    r"\b(saweria|sawer(?:an)?|tako(?:\.id)?|trakteer|sociabuzz|bagibagi|streamlabs|"
    r"streamelements|ko-?fi|mediashare|media\s*share|medshare|kicks?\s+gift|botrix)\b",
    re.IGNORECASE,
)
_MEDIASHARE_RE = re.compile(r"\b(mediashare|media\s*share|medshare|media\s+request|video\s+request)\b", re.IGNORECASE)
_AMOUNT_RE = re.compile(
    r"(?:\b(?:rp\.?|idr)\s?\d[\d.,]*\s*(?:rb|ribu|k|jt|juta)?\b|\b\d[\d.,]*\s?(?:rb|ribu|k)\b|"
    r"[$€£]\s?\d[\d.,]*|\b\d[\d.,]*\s?(?:usd|eur|kicks?)\b)",
    re.IGNORECASE,
)
_DONATE_VERB_RE = re.compile(
    r"\b(donat(?:e|ed|ion|es)|donasi(?:nya)?|nyawer|menyawer|tipped|tips?|traktir|"
    r"memberikan|mengirim(?:kan)?|ngirim|gifted|subscribed|sub(?:bed)?\s+for)\b",
    re.IGNORECASE,
)
_BOT_AUTHOR_RE = re.compile(
    r"(bot\b|bot$|saweria|tako|trakteer|sociabuzz|streamlabs|streamelements|botrix|nightbot|kickbot|moobot)",
    re.IGNORECASE,
)
# What a streamer (or a TTS voice) says while reading a donation or mediashare.
_SPOKEN_DONATION_RE = re.compile(
    r"(\b(?:makasih|terima\s*kasih|thank\s*you|thanks|matur\s*nuwun|hatur\s*nuhun)\b[^.!?]{0,60}"
    r"\b(?:saweria|sawer(?:an|annya|nya)?|donasi(?:nya)?|tako|trakteer|mediashare|media\s*share|"
    r"medshare|superchat|super\s*chat|donation|donate|tip|rb|ribu|rp)\b)"
    r"|(\b(?:saweria|tako|trakteer|sociabuzz|mediashare|media\s*share|medshare)\b)"
    r"|(\b\w+\s+(?:memberikan|mengirim(?:kan)?|nyawer|donasi)\s+(?:rp\.?\s?)?\d)",
    re.IGNORECASE,
)
_LAUGH_RE = re.compile(
    r"(w+k+w+k+\w*|w{2,}k{2,}|\bha(?:ha)+h?\b|\bhe(?:he)+\b|\bxi(?:xi)+\b|\blo+l+\b|\blmf?ao+\b|"
    r"\bkekw\b|\bomegalul\b|\blul\b|\bngakak\b|\bkocak\b|\banjir\w*\b|\bgila\b|\bpog\w*\b|"
    r":face-with-tears-of-joy:|:rolling-on-the-floor-laughing:|:joy:|:rofl:|😂|🤣|💀|😭)",
    re.IGNORECASE,
)


_DONOR_RE = re.compile(
    r"([\w.]{2,30})\s+(?:baru\s+saja\s+|just\s+)?(?:memberikan|mengirim(?:kan)?|nyawer|menyawer|donated|tipped|sent|gifted)\b",
    re.IGNORECASE,
)
# Overlay alerts that only show "<amount> dari/from <name>" (e.g. "IDR 30.000 dari Budi"), with no platform name.
_AMOUNT_FROM_RE = re.compile(
    r"(?:\b(?:rp\.?|idr)\s?\d[\d.,]*\s*(?:rb|ribu|k|jt|juta)?|[$€£]\s?\d[\d.,]*|\b\d[\d.,]*\s?(?:rb|ribu|usd|eur))"
    r"\s+(?:dari|from|by|oleh)\s+@?([\w.]{2,30})",
    re.IGNORECASE,
)


def _clip_text(text: str, limit: int = MAX_TAG_TEXT) -> str:
    clean = " ".join(str(text or "").replace('"', "'").split())
    return clean if len(clean) <= limit else clean[: limit - 1].rstrip() + "…"


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #


@dataclass
class ChatMessage:
    t: float
    text: str
    author: str = ""
    kind: str = "msg"  # msg | paid | member | sticker
    amount: str = ""


@dataclass
class StreamEvent:
    start: float
    end: float
    kind: str  # mediashare | donation | superchat | membership
    source: str  # chat | ocr | transcript
    who: str = ""
    text: str = ""
    amount: str = ""

    def tag(self) -> str:
        label = {"mediashare": "MEDIASHARE", "superchat": "SUPERCHAT", "membership": "MEMBER"}.get(self.kind, "DONATION")
        parts = [label]
        if self.amount:
            parts.append(self.amount)
        if self.who:
            parts.append(f"from {_clip_text(self.who, 24)}")
        body = " ".join(parts)
        if self.text:
            body += f': "{_clip_text(self.text)}"'
        return f"[{body}]"


@dataclass
class StreamSignals:
    duration: float
    chat_rate: List[float] = field(default_factory=list)  # messages per second, smoothed
    chat_ratio: List[float] = field(default_factory=list)  # rate / local baseline
    laugh_rate: List[float] = field(default_factory=list)  # laugh/emote messages per second
    events: List[StreamEvent] = field(default_factory=list)
    sources: List[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.events.sort(key=lambda e: e.start)
        self._event_starts = [e.start for e in self.events]

    # ---- queries ---------------------------------------------------------- #
    @property
    def has_chat(self) -> bool:
        return any(v > 0 for v in self.chat_rate)

    def has_any(self) -> bool:
        return bool(self.events) or self.has_chat

    def events_in(self, s: float, e: float) -> List[StreamEvent]:
        if not self.events:
            return []
        # Events last at most a few minutes; scan back far enough to catch ones that started earlier.
        lo = bisect_left(self._event_starts, s - 300.0)
        hi = bisect_right(self._event_starts, e)
        return [ev for ev in self.events[lo:hi] if ev.end > s and ev.start < e]

    @staticmethod
    def _series_max(series: Sequence[float], s: float, e: float) -> float:
        if not series:
            return 0.0
        lo = max(0, int(math.floor(s)))
        hi = min(len(series), max(lo + 1, int(math.ceil(e))))
        return max(series[lo:hi]) if hi > lo else 0.0

    def chat_ratio_after(self, s: float, e: float) -> float:
        """Peak chat activity that answers [s, e], allowing for viewers' reaction lag."""
        return self._series_max(self.chat_ratio, s + CHAT_LAG_MIN_S, e + CHAT_LAG_MAX_S)

    def laugh_after(self, s: float, e: float) -> float:
        return self._series_max(self.laugh_rate, s + CHAT_LAG_MIN_S, e + CHAT_LAG_MAX_S)

    def line_tags(self, s: float, e: float, *, seen_events: Optional[set] = None) -> str:
        """Compact tags for one transcript line; each event is described once, at its first line."""
        tags: List[str] = []
        for ev in self.events_in(s, e):
            key = id(ev)
            if seen_events is not None:
                if key in seen_events:
                    continue
                seen_events.add(key)
            tags.append(ev.tag())
        ratio = self.chat_ratio_after(s, e)
        if ratio >= CHAT_SPIKE_RATIO:
            laugh = self.laugh_after(s, e)
            tags.append(f"[CHAT x{ratio:.1f}{' LOL' if laugh >= 0.5 else ''}]")
        return " ".join(tags)

    def window_score(self, s: float, e: float) -> float:
        """0..1 'something happened here' score for the zero-API ranker."""
        ev_v = 0.0
        for ev in self.events_in(s - 5.0, e):
            weight = 0.85 if ev.kind == "mediashare" else 0.6
            # A clip that holds the whole setup (event start) and the reaction after it scores best.
            if s - 5.0 <= ev.start <= e - 8.0:
                weight += 0.15
            ev_v = max(ev_v, min(1.0, weight))
        ratio = self.chat_ratio_after(s, e)
        chat_v = 0.0 if ratio <= 1.2 else min(1.0, (ratio - 1.2) / 3.0)
        laugh_v = min(1.0, self.laugh_after(s, e) / 1.5)
        return round(min(1.0, 0.55 * ev_v + 0.40 * max(chat_v, 0.8 * laugh_v) + 0.15 * ev_v * chat_v), 4)

    def window_labels(self, s: float, e: float) -> List[str]:
        labels: List[str] = []
        kinds = {ev.kind for ev in self.events_in(s - 5.0, e)}
        if "mediashare" in kinds:
            labels.append("Mediashare")
        elif kinds & {"donation", "superchat", "membership"}:
            labels.append("Donation")
        if self.chat_ratio_after(s, e) >= CHAT_SPIKE_RATIO:
            labels.append("Chat Spike")
        return labels

    def mediashare_start_before(self, start: float, end: float) -> Optional[float]:
        """Start of a mediashare/donation that begins shortly before a clip and is answered inside it."""
        best: Optional[float] = None
        for ev in self.events_in(start - MEDIASHARE_PULL_BACK_S, end):
            if ev.start < start and ev.start >= start - MEDIASHARE_PULL_BACK_S:
                if best is None or ev.start < best:
                    best = ev.start
        return best

    def summary(self) -> Dict:
        kinds: Dict[str, int] = {}
        for ev in self.events:
            kinds[ev.kind] = kinds.get(ev.kind, 0) + 1
        return {
            "sources": list(self.sources),
            "events": kinds,
            "chat_spikes": sum(1 for v in self.chat_ratio if v >= CHAT_SPIKE_RATIO),
        }


# --------------------------------------------------------------------------- #
# Chat replay parsing
# --------------------------------------------------------------------------- #


def _runs_text(runs: Iterable) -> str:
    out: List[str] = []
    for run in runs or []:
        if not isinstance(run, dict):
            continue
        if "text" in run:
            out.append(str(run["text"]))
        elif isinstance(run.get("emoji"), dict):
            emoji = run["emoji"]
            shortcuts = emoji.get("shortcuts") or []
            out.append(str(shortcuts[0]) if shortcuts else str(emoji.get("emojiId") or ""))
    return "".join(out).strip()


def _simple_text(obj) -> str:
    if isinstance(obj, dict):
        if "simpleText" in obj:
            return str(obj["simpleText"])
        return _runs_text(obj.get("runs"))
    return str(obj or "")


def parse_youtube_live_chat(lines: Iterable[str]) -> List[ChatMessage]:
    """Parse yt-dlp's ``*.live_chat.json`` (one JSON object per line) into timed messages."""
    messages: List[ChatMessage] = []
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        replay = obj.get("replayChatItemAction") if isinstance(obj, dict) else None
        if not isinstance(replay, dict):
            continue
        try:
            t = float(replay.get("videoOffsetTimeMsec") or 0) / 1000.0
        except (TypeError, ValueError):
            continue
        for action in replay.get("actions") or []:
            item = ((action or {}).get("addChatItemAction") or {}).get("item") or {}
            for key, kind in (
                ("liveChatTextMessageRenderer", "msg"),
                ("liveChatPaidMessageRenderer", "paid"),
                ("liveChatPaidStickerRenderer", "sticker"),
                ("liveChatMembershipItemRenderer", "member"),
                ("liveChatSponsorshipsGiftPurchaseAnnouncementRenderer", "member"),
            ):
                rend = item.get(key)
                if not isinstance(rend, dict):
                    continue
                if key == "liveChatSponsorshipsGiftPurchaseAnnouncementRenderer":
                    header = (rend.get("header") or {}).get("liveChatSponsorshipsHeaderRenderer") or {}
                    author = _simple_text(header.get("authorName"))
                    text = _simple_text(header.get("primaryText"))
                else:
                    author = _simple_text(rend.get("authorName"))
                    text = _runs_text((rend.get("message") or {}).get("runs"))
                    if kind == "member" and not text:
                        text = _simple_text(rend.get("headerSubtext"))
                amount = _simple_text(rend.get("purchaseAmountText"))
                messages.append(ChatMessage(t=max(0.0, t), text=text, author=author, kind=kind, amount=amount))
                break
    messages.sort(key=lambda m: m.t)
    return messages


def load_youtube_live_chat(path: str) -> List[ChatMessage]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return parse_youtube_live_chat(fh)
    except OSError:
        return []


def parse_kick_messages(payloads: Iterable[Dict], vod_start_ts: float) -> List[ChatMessage]:
    """Turn Kick chat-history API pages into messages timed relative to the VOD start."""
    from datetime import datetime

    seen: set = set()
    messages: List[ChatMessage] = []
    for page in payloads:
        data = (page or {}).get("data") if isinstance(page, dict) else None
        items = (data or {}).get("messages") if isinstance(data, dict) else None
        for m in items or []:
            if not isinstance(m, dict):
                continue
            mid = m.get("id")
            if mid is not None:
                if mid in seen:
                    continue
                seen.add(mid)
            created = str(m.get("created_at") or "")
            try:
                ts = datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
            sender = m.get("sender") or {}
            mtype = str(m.get("type") or "message").lower()
            kind = "msg"
            amount = ""
            if mtype not in ("message", "reply"):
                kind = "paid" if "gift" in mtype or "kick" in mtype or "tip" in mtype else "member"
                meta = m.get("metadata")
                if isinstance(meta, str):
                    try:
                        meta = json.loads(meta)
                    except ValueError:
                        meta = {}
                if isinstance(meta, dict):
                    amt = meta.get("amount") or meta.get("kicks") or (meta.get("gift") or {}).get("amount")
                    if amt:
                        amount = f"{amt} KICKS"
            messages.append(ChatMessage(
                t=max(0.0, ts - vod_start_ts),
                text=str(m.get("content") or ""),
                author=str(sender.get("username") or sender.get("slug") or ""),
                kind=kind,
                amount=amount,
            ))
    messages.sort(key=lambda x: x.t)
    return messages


def _rolling_median(values: Sequence[float], half_window: int) -> List[float]:
    n = len(values)
    if n == 0:
        return []
    try:
        import numpy as np  # type: ignore

        arr = np.asarray(values, dtype=np.float64)
        out = np.empty(n)
        for i in range(n):
            out[i] = np.median(arr[max(0, i - half_window): min(n, i + half_window + 1)])
        return out.tolist()
    except Exception:
        out_l: List[float] = []
        for i in range(n):
            window = sorted(values[max(0, i - half_window): min(n, i + half_window + 1)])
            out_l.append(window[len(window) // 2])
        return out_l


def _smooth(values: Sequence[float], radius: int) -> List[float]:
    n = len(values)
    if n == 0 or radius <= 0:
        return list(values)
    prefix = [0.0]
    for v in values:
        prefix.append(prefix[-1] + v)
    out = []
    for i in range(n):
        lo = max(0, i - radius)
        hi = min(n, i + radius + 1)
        out.append((prefix[hi] - prefix[lo]) / float(hi - lo))
    return out


def chat_timelines(messages: Sequence[ChatMessage], duration: float) -> Tuple[List[float], List[float], List[float]]:
    """Return per-second (smoothed rate, rate / local baseline, laugh rate)."""
    n = max(1, int(math.ceil(max(duration, messages[-1].t + 1.0 if messages else 1.0))))
    counts = [0.0] * n
    laughs = [0.0] * n
    for m in messages:
        i = min(n - 1, max(0, int(m.t)))
        counts[i] += 1.0
        if _LAUGH_RE.search(m.text or ""):
            laughs[i] += 1.0
    rate = _smooth(counts, 2)
    laugh_rate = _smooth(laughs, 2)
    if not any(rate):
        return rate, [0.0] * n, laugh_rate
    # Baseline over ~3 minutes so a stream that slowly gets busier is not one long spike.
    base = _rolling_median(_smooth(counts, 7), 90)
    overall = sorted(c for c in rate if c > 0)
    floor = max(0.2, overall[len(overall) // 4] if overall else 0.2)
    ratio = [r / max(b, floor) for r, b in zip(rate, base)]
    return rate, ratio, laugh_rate


def is_donation_message(m: ChatMessage) -> bool:
    if m.kind in ("paid", "sticker", "member"):
        return True
    text = m.text or ""
    bot = bool(_BOT_AUTHOR_RE.search(m.author or ""))
    platform = bool(_DONATION_PLATFORM_RE.search(text))
    amount = bool(_AMOUNT_RE.search(text))
    verb = bool(_DONATE_VERB_RE.search(text))
    if bot and (platform or amount or verb):
        return True
    # Viewers talk about donations too ("donate & mediashare mati"), so an unknown author needs all three.
    return platform and amount and verb


def chat_events(messages: Sequence[ChatMessage]) -> List[StreamEvent]:
    """Paid messages and donation-bot announcements become timed events."""
    events: List[StreamEvent] = []
    for m in messages:
        if not is_donation_message(m):
            continue
        if m.kind == "paid" or m.kind == "sticker":
            kind = "superchat"
        elif m.kind == "member":
            kind = "membership"
        elif _MEDIASHARE_RE.search(m.text or ""):
            kind = "mediashare"
        else:
            kind = "donation"
        amount = m.amount
        if not amount:
            found = _AMOUNT_RE.search(m.text or "")
            amount = found.group(0).strip() if found else ""
        # Bots post right as the alert shows; paid chat appears when sent. Either way it is on screen ~10-30s.
        hold = 30.0 if kind == "mediashare" else 12.0
        who = "" if _BOT_AUTHOR_RE.search(m.author or "") else m.author
        events.append(StreamEvent(start=m.t, end=m.t + hold, kind=kind, source="chat", who=who, text=m.text, amount=amount))
    return _merge_events(events)


def _merge_events(events: List[StreamEvent], gap: float = 4.0) -> List[StreamEvent]:
    """Merge duplicates of one alert seen by several sources or frames."""
    merged: List[StreamEvent] = []
    for ev in sorted(events, key=lambda e: e.start):
        if merged:
            last = merged[-1]
            same_kind = last.kind == ev.kind or "mediashare" in (last.kind, ev.kind)
            if same_kind and ev.start <= last.end + gap and (not ev.who or not last.who or ev.who == last.who):
                last.end = max(last.end, ev.end)
                if ev.kind == "mediashare":
                    last.kind = "mediashare"
                last.who = last.who or ev.who
                last.text = last.text or ev.text
                last.amount = last.amount or ev.amount
                if ev.source not in last.source.split("+"):
                    last.source = f"{last.source}+{ev.source}"
                continue
        merged.append(StreamEvent(**{k: getattr(ev, k) for k in ("start", "end", "kind", "source", "who", "text", "amount")}))
    return merged


# --------------------------------------------------------------------------- #
# Transcript cues
# --------------------------------------------------------------------------- #


def transcript_events(segments: Sequence[Dict]) -> List[StreamEvent]:
    """Donations and mediashares the streamer or a TTS voice reads out loud."""
    events: List[StreamEvent] = []
    for seg in segments:
        text = str(seg.get("text") or "")
        if not _SPOKEN_DONATION_RE.search(text):
            continue
        s = float(seg.get("start", 0.0))
        e = float(seg.get("end", s))
        kind = "mediashare" if _MEDIASHARE_RE.search(text) else "donation"
        found = _AMOUNT_RE.search(text)
        events.append(StreamEvent(
            start=s, end=max(e, s + 6.0), kind=kind, source="transcript",
            text="", amount=found.group(0).strip() if found else "",
        ))
    return _merge_events(events, gap=6.0)


# --------------------------------------------------------------------------- #
# Overlay OCR (optional)
# --------------------------------------------------------------------------- #

_OCR_ENGINE = None
_OCR_FRAME_W = 960
_OCR_FRAME_H = 540
OCR_MAX_FRAMES = 1200
# A paid alert still on screen this long is a mediashare video, not a short donation pop-up.
OCR_MEDIASHARE_MIN_S = 12.0


def _load_ocr_engine():
    global _OCR_ENGINE
    if _OCR_ENGINE is not None:
        return _OCR_ENGINE or None
    try:
        from rapidocr_onnxruntime import RapidOCR  # type: ignore

        _OCR_ENGINE = RapidOCR()
    except Exception:
        try:
            from rapidocr import RapidOCR  # type: ignore

            _OCR_ENGINE = RapidOCR()
        except Exception:
            _OCR_ENGINE = False
    if _OCR_ENGINE:
        import logging

        # RapidOCR logs a warning for every frame without text, which is most of them.
        logging.getLogger("RapidOCR").setLevel(logging.ERROR)
    return _OCR_ENGINE or None


def ocr_available() -> bool:
    return _load_ocr_engine() is not None


def _ocr_lines(engine, frame) -> List[str]:
    try:
        result = engine(frame)
    except Exception:
        return []
    # rapidocr_onnxruntime returns (list, elapsed); rapidocr>=2 returns an object with .txts
    if isinstance(result, tuple):
        rows = result[0] or []
        return [str(r[1]) for r in rows if isinstance(r, (list, tuple)) and len(r) >= 2]
    txts = getattr(result, "txts", None)
    return [str(t) for t in (txts or [])]


def classify_overlay_text(lines: Sequence[str]) -> Optional[StreamEvent]:
    """Decide whether one frame's on-screen text is a donation/mediashare alert."""
    joined = " | ".join(x.strip() for x in lines if x and x.strip())
    if not joined:
        return None
    platform = _DONATION_PLATFORM_RE.search(joined)
    amount = _AMOUNT_RE.search(joined)
    verb = _DONATE_VERB_RE.search(joined)
    amount_from = _AMOUNT_FROM_RE.search(joined)
    if not platform and not (amount and verb) and not amount_from:
        return None
    kind = "mediashare" if _MEDIASHARE_RE.search(joined) else "donation"
    # Alerts are usually "<name> donated <amount>" or "<amount> dari <name>", plus the viewer's message.
    who = ""
    who_m = _DONOR_RE.search(joined) or amount_from
    if who_m:
        who = who_m.group(1)
    msg = ""
    for line in sorted(lines, key=len, reverse=True):
        clean = line.strip()
        if len(clean) < 4:
            continue
        if (_DONATION_PLATFORM_RE.search(clean) or _AMOUNT_RE.search(clean) or _DONATE_VERB_RE.search(clean)
                or _AMOUNT_FROM_RE.search(clean)):
            continue
        msg = clean
        break
    return StreamEvent(
        start=0.0, end=0.0, kind=kind, source="ocr", who=who, text=msg,
        amount=amount.group(0).strip() if amount else "",
    )


def ocr_overlay_events(
    video_path: Optional[str],
    duration: float,
    *,
    step_s: Optional[float] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    time_budget_s: float = 900.0,
) -> List[StreamEvent]:
    """Sample frames and OCR them for donation/mediashare alerts. Needs RapidOCR; returns [] without it."""
    if not video_path or not os.path.isfile(video_path) or duration <= 0:
        return []
    engine = _load_ocr_engine()
    if engine is None:
        return []
    try:
        import numpy as np  # type: ignore
    except Exception:
        return []
    # Mediashare clips stay up 15-60s, so a frame every few seconds catches them; cap total work.
    step = float(step_s or max(3.0, duration / OCR_MAX_FRAMES))
    frame_bytes = _OCR_FRAME_W * _OCR_FRAME_H * 3
    cmd = [
        "ffmpeg", "-loglevel", "error", "-i", video_path,
        "-vf", f"fps=1/{step:.3f},scale={_OCR_FRAME_W}:{_OCR_FRAME_H}",
        "-f", "rawvideo", "-pix_fmt", "bgr24", "-",
    ]
    events: List[StreamEvent] = []
    started = time.monotonic()
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return []
    idx = 0
    try:
        while True:
            if cancel_check and cancel_check():
                break
            if time.monotonic() - started > time_budget_s:
                print(f"[signals/ocr] time budget reached at {idx * step:.0f}s", flush=True)
                break
            buf = proc.stdout.read(frame_bytes) if proc.stdout else b""
            if len(buf) < frame_bytes:
                break
            t = idx * step
            idx += 1
            frame = np.frombuffer(buf, dtype=np.uint8).reshape(_OCR_FRAME_H, _OCR_FRAME_W, 3)
            ev = classify_overlay_text(_ocr_lines(engine, frame))
            if ev:
                ev.start = max(0.0, t - step * 0.5)
                ev.end = t + step
                events.append(ev)
    finally:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
    merged = _merge_events(events, gap=step * 1.5)
    return label_long_alerts(merged, step)


def label_long_alerts(events: List[StreamEvent], step: float) -> List[StreamEvent]:
    """Mediashare overlays rarely print the word "mediashare", but they stay up for the whole video.

    An OCR alert seen on two or more sampled frames that spans at least OCR_MEDIASHARE_MIN_S
    is labelled a mediashare. One hit spans 1.5 steps, two consecutive hits span 2.5 steps.
    """
    min_span = max(OCR_MEDIASHARE_MIN_S, step * 2.4)
    for ev in events:
        if ev.kind == "donation" and ev.source == "ocr" and (ev.end - ev.start) >= min_span:
            ev.kind = "mediashare"
    return events


# --------------------------------------------------------------------------- #
# Builder
# --------------------------------------------------------------------------- #


def build_stream_signals(
    *,
    duration: float,
    segments: Sequence[Dict] = (),
    chat_messages: Optional[Sequence[ChatMessage]] = None,
    video_path: Optional[str] = None,
    use_ocr: bool = False,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> StreamSignals:
    """Collect every available signal into one timeline. Never raises for a missing source."""
    duration = float(duration or 0.0)
    if duration <= 0 and segments:
        duration = max(float(s.get("end", 0.0)) for s in segments)
    sources: List[str] = []
    events: List[StreamEvent] = []
    rate: List[float] = []
    ratio: List[float] = []
    laugh: List[float] = []

    if chat_messages:
        rate, ratio, laugh = chat_timelines(chat_messages, duration)
        events.extend(chat_events(chat_messages))
        sources.append("chat")

    tx_events = transcript_events(segments)
    if tx_events:
        events.extend(tx_events)
        sources.append("transcript")

    if use_ocr and not ocr_available():
        print(
            "[signals/ocr] RapidOCR is not installed, so on-screen mediashare/donation alerts are skipped. "
            "Install requirements-signals.txt to enable it.",
            flush=True,
        )
        use_ocr = False
    if use_ocr:
        try:
            ocr_events = ocr_overlay_events(video_path, duration, cancel_check=cancel_check)
        except Exception as exc:  # OCR is a bonus; a crash there must not fail the job
            print(f"[signals/ocr] skipped: {exc}", flush=True)
            ocr_events = []
        if ocr_events:
            events.extend(ocr_events)
            sources.append("ocr")

    return StreamSignals(
        duration=duration,
        chat_rate=rate,
        chat_ratio=ratio,
        laugh_rate=laugh,
        events=_merge_events(events, gap=6.0),
        sources=sources,
    )


SIGNAL_PROMPT_RULE = (
    "- LIVESTREAM SIGNALS are tagged on transcript lines. [MEDIASHARE ...] = a viewer's paid video/meme overlay "
    "starts playing on stream; [DONATION ...]/[SUPERCHAT ...]/[MEMBER ...] = a paid alert or TTS message; "
    "[CHAT xN] = live chat was N times busier than normal right after this line (LOL = laughing/emote flood); "
    "The streamer reacting to a mediashare or donation is a top viral "
    "format: start such a clip 1-3 lines BEFORE the tag (the setup) and end after the streamer's reaction lands "
    "(the payoff). Treat chat spikes as the climax. Text spoken by the mediashare video or a TTS "
    "voice is not the streamer talking.\n"
)
