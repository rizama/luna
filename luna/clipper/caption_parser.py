# SPDX-License-Identifier: AGPL-3.0-or-later
# This file is part of Luna. See LICENSE and NOTICE at the repository root.
#
# Custom subtitle/transcript parsing concepts are adapted from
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

"""Pure parsers for manually uploaded subtitle (.srt) and timestamped text (.txt) transcripts."""

import html
import math
import re
from typing import Any, Dict, List, Optional

MAX_TRANSCRIPT_BYTES = 5 * 1024 * 1024
MAX_TRANSCRIPT_SEGMENTS = 50000

_CLOCK_TOKEN = r"\d{1,3}:\d{1,2}(?::\d{1,2})?(?:[.,]\d{1,3})?"
_BRACKET_RANGE_RE = re.compile(
    rf"^\s*\[\s*({_CLOCK_TOKEN})\s*[-–—]\s*({_CLOCK_TOKEN})\s*\]\s*(.*)$"
)
_BRACKET_SINGLE_RE = re.compile(rf"^\s*\[\s*({_CLOCK_TOKEN})\s*\]\s*(.*)$")
_BARE_RANGE_RE = re.compile(rf"^\s*({_CLOCK_TOKEN})\s*[-–—]\s*(.*)$")
_BARE_SINGLE_RE = re.compile(rf"^\s*({_CLOCK_TOKEN})\s+(.+)$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ASS_TAG_RE = re.compile(r"\{\\[^}]*\}")


class CaptionParseError(ValueError):
    """Raised when a transcript file cannot be parsed into valid segments."""


def _parse_clock(token: str) -> float:
    raw = str(token or "").strip().replace(",", ".")
    parts = raw.split(":")
    if len(parts) not in (2, 3):
        raise CaptionParseError(f"Invalid timestamp: {token!r}")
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
        raise CaptionParseError(f"Invalid timestamp: {token!r}") from exc
    if hours < 0 or minutes < 0 or seconds < 0 or not math.isfinite(seconds):
        raise CaptionParseError(f"Invalid timestamp: {token!r}")
    if len(parts) == 3 and minutes >= 60:
        raise CaptionParseError(f"Invalid timestamp: {token!r}")
    if seconds >= 60:
        raise CaptionParseError(f"Invalid timestamp: {token!r}")
    return hours * 3600.0 + minutes * 60.0 + seconds


def _clean_text(text: str) -> str:
    cleaned = html.unescape(str(text or ""))
    cleaned = _ASS_TAG_RE.sub("", cleaned)
    cleaned = _HTML_TAG_RE.sub("", cleaned)
    return " ".join(cleaned.split()).strip()


def _finalize_segments(raw: List[Dict[str, Optional[float]]]) -> List[Dict[str, Any]]:
    ordered = sorted(raw, key=lambda item: float(item["start"]))
    out: List[Dict[str, Any]] = []
    for idx, item in enumerate(ordered):
        start = float(item["start"])
        end = item.get("end")
        if end is None:
            if idx + 1 < len(ordered):
                end = float(ordered[idx + 1]["start"])
            else:
                end = start + 4.0
        end = float(end)
        if end <= start:
            end = start + 0.5
        start = round(max(0.0, start), 3)
        end = round(max(0.0, end), 3)
        if end <= start:
            end = round(start + 0.5, 3)
        out.append({"start": start, "end": end, "text": str(item.get("text") or "")})
    return out


def parse_srt(content: str) -> List[Dict[str, Any]]:
    """Parse SubRip (.srt) text into ordered transcript segments."""
    text = str(content or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    raw: List[Dict[str, Optional[float]]] = []
    current_start: Optional[float] = None
    current_end: Optional[float] = None
    current_text: List[str] = []

    def _flush() -> None:
        nonlocal current_start, current_end, current_text
        if current_start is not None and current_end is not None:
            cleaned = _clean_text(" ".join(current_text))
            if cleaned:
                raw.append({"start": current_start, "end": current_end, "text": cleaned})
        current_start = None
        current_end = None
        current_text = []

    for line in text.split("\n"):
        stripped = line.strip()
        if "-->" in stripped:
            _flush()
            left, _, right = stripped.partition("-->")
            left_token = left.strip().split()[0] if left.strip() else ""
            right_token = right.strip().split()[0] if right.strip() else ""
            try:
                current_start = _parse_clock(left_token)
                current_end = _parse_clock(right_token)
            except CaptionParseError:
                current_start = None
                current_end = None
            continue
        if current_start is None and current_end is None:
            continue
        if not stripped:
            _flush()
            continue
        current_text.append(stripped)
    _flush()
    return _finalize_segments(raw)


def parse_txt(content: str) -> List[Dict[str, Any]]:
    """Parse timestamped plain text lines into ordered transcript segments."""
    text = str(content or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    raw: List[Dict[str, Optional[float]]] = []
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        match = _BRACKET_RANGE_RE.match(stripped)
        if match:
            try:
                start = _parse_clock(match.group(1))
                end: Optional[float] = _parse_clock(match.group(2))
            except CaptionParseError:
                continue
            cleaned = _clean_text(match.group(3))
            if cleaned:
                raw.append({"start": start, "end": end, "text": cleaned})
            continue
        match = _BRACKET_SINGLE_RE.match(stripped)
        if match:
            try:
                start = _parse_clock(match.group(1))
            except CaptionParseError:
                continue
            cleaned = _clean_text(match.group(2))
            if cleaned:
                raw.append({"start": start, "end": None, "text": cleaned})
            continue
        match = _BARE_RANGE_RE.match(stripped)
        if match:
            try:
                start = _parse_clock(match.group(1))
            except CaptionParseError:
                continue
            cleaned = _clean_text(match.group(2))
            if cleaned:
                raw.append({"start": start, "end": None, "text": cleaned})
            continue
        match = _BARE_SINGLE_RE.match(stripped)
        if match:
            try:
                start = _parse_clock(match.group(1))
            except CaptionParseError:
                continue
            cleaned = _clean_text(match.group(2))
            if cleaned:
                raw.append({"start": start, "end": None, "text": cleaned})
    return _finalize_segments(raw)


def parse_transcript(data: bytes, filename: str) -> Dict[str, Any]:
    """Validate raw uploaded bytes and filename, returning parsed transcript data."""
    original = str(filename or "").strip().replace("\\", "/").split("/")[-1]
    original = "".join(ch for ch in original if ord(ch) >= 32 and ord(ch) != 127).strip()
    if not original:
        raise CaptionParseError("filename is required.")
    lower = original.lower()
    if lower.endswith(".srt"):
        fmt = "srt"
    elif lower.endswith(".txt"):
        fmt = "txt"
    else:
        raise CaptionParseError("Unsupported file type. Upload a .srt or .txt transcript.")
    if data is None:
        data = b""
    if len(data) == 0:
        raise CaptionParseError("Transcript file is empty.")
    if len(data) > MAX_TRANSCRIPT_BYTES:
        raise CaptionParseError("Transcript file exceeds the 5 MB limit.")
    if b"\x00" in data:
        raise CaptionParseError("Transcript file looks binary. Upload a UTF-8 .srt or .txt file.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CaptionParseError(
            "Transcript file is not valid UTF-8 text. Upload a UTF-8 .srt or .txt file."
        ) from exc
    segments = parse_srt(text) if fmt == "srt" else parse_txt(text)
    if not segments:
        raise CaptionParseError(
            "No valid timestamped segments found. Use .srt or timestamped .txt (e.g. [00:12] text)."
        )
    if len(segments) > MAX_TRANSCRIPT_SEGMENTS:
        raise CaptionParseError("Transcript file has too many segments (maximum 50,000).")
    duration = round(float(segments[-1]["end"]), 3)
    return {
        "filename": original,
        "format": fmt,
        "segments": segments,
        "duration": duration,
        "segment_count": len(segments),
    }
