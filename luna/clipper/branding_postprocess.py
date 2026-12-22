# SPDX-License-Identifier: AGPL-3.0-or-later
# This file is part of Luna. See LICENSE and NOTICE at the repository root.
#
# Headline banner, watermark overlay, Hook SFX/voice boost, subtitle controls, and
# filename prefix/suffix concepts are adapted from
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

"""One-pass Pillow + FFmpeg overlay post-processing for /analyze renders."""

import math
import os
import re
import shutil
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw, ImageFont

from .clipper import _get_encoder_flags, _probe_has_audio, _run_ffmpeg

MAX_INLINE_OVERLAYS = 40
MAX_HEADLINE_CHARS = 180
DEFAULT_HEADLINE_FONT = "bundled:poppins_extrabold"
DEFAULT_WATERMARK_FONT = "bundled:montserrat_bold"
DEFAULT_SUBTITLE_FONT = "bundled:montserrat_bold"

DURATION_MODES = frozenset({"entire", "5s", "10s"})
TEXT_CASES = frozenset({"original", "uppercase", "capitalize", "lowercase"})
BG_STYLES = frozenset({"pill_dark", "pill_light", "none"})
WATERMARK_PRESETS = frozenset({
    "top_left", "top_center", "top_right",
    "middle_left", "center", "middle_right",
    "bottom_left", "bottom_center", "bottom_right",
    "custom",
})
WATERMARK_MODES = frozenset({"image", "text"})

_EMOJI_FONT_CANDIDATES = [
    "/System/Library/Fonts/Apple Color Emoji.ttc",
    "/System/Library/Fonts/Supplemental/Apple Color Emoji.ttc",
    r"C:\Windows\Fonts\seguiemj.ttf",
    "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
    "/usr/share/fonts/noto/NotoColorEmoji.ttf",
    "/usr/share/fonts/truetype/emoji/NotoColorEmoji.ttf",
]
_EMOJI_STRIKE_SIZES = [32, 40, 48, 64, 96, 109, 128, 160]
_EMOJI_FONT_CACHE: Dict[Tuple[str, int], Any] = {}
_EMOJI_FONT_PATH: Optional[str] = None
_EMOJI_FONT_PATH_RESOLVED = False
_EMOJI_STRIP_CACHE: Dict[Tuple[str, str, int], Optional[Image.Image]] = {}


class BrandingValidationError(ValueError):
    """Invalid branding options."""


def _clean_text(value: Any, max_len: int, *, strip: bool = True) -> str:
    text = "".join(
        ch if ord(ch) >= 32 and ord(ch) != 127 else " "
        for ch in str(value or "")
    )
    if strip:
        text = " ".join(text.split()).strip()
    else:
        text = re.sub(r"[ \t]+", " ", text)
    return text[:max_len]


def apply_text_case(text: str, mode: str) -> str:
    value = str(text or "")
    if mode == "uppercase":
        return value.upper()
    if mode == "lowercase":
        return value.lower()
    if mode == "capitalize":
        return re.sub(
            r"([A-Za-z]+(?:'[A-Za-z]+)?)",
            lambda m: m.group(1)[0].upper() + m.group(1)[1:].lower(),
            value,
        )
    return value


def compose_headline_text(title: Any, headline_cfg: Dict[str, Any]) -> str:
    prefix = str(headline_cfg.get("prefix") or "")
    suffix = str(headline_cfg.get("suffix") or "")
    raw = f"{prefix}{str(title or '')}{suffix}"
    raw = _clean_text(raw, MAX_HEADLINE_CHARS)
    transformed = apply_text_case(raw, str(headline_cfg.get("text_case") or "original"))
    return transformed.strip()[:MAX_HEADLINE_CHARS].strip()


def sanitize_filename_part(raw: Any) -> str:
    text = "".join(
        ch for ch in str(raw or "") if ord(ch) >= 32 and ord(ch) != 127
    )
    text = text.replace("..", "")
    text = re.sub(r'[\\/:*?"<>|]', "", text)
    text = re.sub(r"[^A-Za-z0-9._ -]", "", text)
    text = text.replace(" ", "_")
    text = re.sub(r"_{2,}", "_", text)
    text = text.strip(" .")
    text = text[:40]
    return text


def _slugify_title(title: Any, fallback: str = "clip", max_len: int = 80) -> str:
    clean = _clean_text(title, 180)
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", clean)
    slug = re.sub(r"_{2,}", "_", slug).strip("_")
    return slug[:max_len] or fallback


def build_individual_filename(index: int, title: Any, filename_cfg: Dict[str, Any]) -> str:
    prefix = sanitize_filename_part(filename_cfg.get("prefix"))
    suffix = sanitize_filename_part(filename_cfg.get("suffix"))
    slug = _slugify_title(title, fallback="clip")
    fixed = len(prefix) + 2 + 1 + len(suffix)
    slug_limit = max(1, min(80, 120 - fixed))
    slug = slug[:slug_limit].strip("_") or "clip"
    stem = f"{prefix}{int(index):02d}_{slug}{suffix}"[:120].strip(" .")
    if not stem:
        stem = f"clip_{int(index):02d}"
    return f"{stem}.mp4"


def build_merged_filename(title: Any, filename_cfg: Dict[str, Any]) -> str:
    prefix = sanitize_filename_part(filename_cfg.get("prefix"))
    suffix = sanitize_filename_part(filename_cfg.get("suffix"))
    slug = _slugify_title(title, fallback="compilation")
    fixed = len(prefix) + len(suffix)
    slug_limit = max(1, min(80, 120 - fixed))
    slug = slug[:slug_limit].strip("_") or "compilation"
    stem = f"{prefix}{slug}{suffix}"[:120].strip(" .")
    if not stem:
        stem = "compilation"
    return f"{stem}.mp4"


def _dict_section(raw: Dict[str, Any], key: str) -> Dict[str, Any]:
    value = raw.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise BrandingValidationError(f"branding.{key} must be an object.")
    return value


def _bool_value(value: Any, field: str, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    raise BrandingValidationError(f"{field} must be a boolean.")


def _int_value(value: Any, field: str, default: int, lo: int, hi: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise BrandingValidationError(f"{field} must be an integer.")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise BrandingValidationError(f"{field} must be an integer.") from exc
    if not math.isfinite(num) or not num.is_integer():
        raise BrandingValidationError(f"{field} must be an integer.")
    ivalue = int(num)
    if ivalue < lo or ivalue > hi:
        raise BrandingValidationError(f"{field} must be between {lo} and {hi}.")
    return ivalue


def _float_value(value: Any, field: str, default: float, lo: float, hi: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool):
        raise BrandingValidationError(f"{field} must be a number.")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise BrandingValidationError(f"{field} must be a number.") from exc
    if not math.isfinite(num):
        raise BrandingValidationError(f"{field} must be a finite number.")
    if num < lo or num > hi:
        raise BrandingValidationError(f"{field} must be between {lo} and {hi}.")
    return num


def _choice_value(value: Any, field: str, default: str, allowed: frozenset) -> str:
    if value is None or value == "":
        return default
    text = str(value).strip().lower()
    if text not in allowed:
        raise BrandingValidationError(f"Unsupported {field}.")
    return text


def normalize_branding(raw: Any) -> Dict[str, Any]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise BrandingValidationError("branding must be an object.")

    h_raw = _dict_section(raw, "headline")
    headline: Dict[str, Any] = {
        "enabled": _bool_value(h_raw.get("enabled"), "headline.enabled", False),
        "prefix": _clean_text(h_raw.get("prefix"), 40, strip=False),
        "suffix": _clean_text(h_raw.get("suffix"), 40, strip=False),
        "duration_mode": _choice_value(h_raw.get("duration_mode"), "headline.duration_mode", "5s", DURATION_MODES),
        "font_size": _int_value(h_raw.get("font_size"), "headline.font_size", 48, 24, 96),
        "text_case": _choice_value(h_raw.get("text_case"), "headline.text_case", "uppercase", TEXT_CASES),
        "pos_x": _float_value(h_raw.get("pos_x"), "headline.pos_x", 50.0, 0.0, 100.0),
        "pos_y": _float_value(h_raw.get("pos_y"), "headline.pos_y", 14.0, 0.0, 100.0),
        "bg_style": _choice_value(h_raw.get("bg_style"), "headline.bg_style", "pill_dark", BG_STYLES),
        "clip_titles": {},
    }
    # font_id is free-form (bundled or custom), not a fixed enum.
    headline["font_id"] = str(h_raw.get("font_id") if h_raw.get("font_id") not in (None, "") else DEFAULT_HEADLINE_FONT).strip()
    clip_titles = h_raw.get("clip_titles")
    if isinstance(clip_titles, dict):
        for key, value in clip_titles.items():
            if value is None:
                continue
            ckey = str(key).strip()
            if ckey:
                headline["clip_titles"][ckey] = _clean_text(value, MAX_HEADLINE_CHARS)

    w_raw = _dict_section(raw, "watermark")
    watermark: Dict[str, Any] = {
        "enabled": _bool_value(w_raw.get("enabled"), "watermark.enabled", False),
        "mode": _choice_value(w_raw.get("mode"), "watermark.mode", "image", WATERMARK_MODES),
        "asset_id": str(w_raw.get("asset_id") or "").strip(),
        "text": _clean_text(w_raw.get("text"), 60),
        "font_id": str(w_raw.get("font_id") if w_raw.get("font_id") not in (None, "") else DEFAULT_WATERMARK_FONT).strip(),
        "scale_pct": _float_value(w_raw.get("scale_pct"), "watermark.scale_pct", 18.0, 5.0, 50.0),
        "opacity_pct": _int_value(w_raw.get("opacity_pct"), "watermark.opacity_pct", 70, 10, 100),
        "preset": _choice_value(w_raw.get("preset"), "watermark.preset", "top_right", WATERMARK_PRESETS),
        "pos_x": _float_value(w_raw.get("pos_x"), "watermark.pos_x", 88.0, 0.0, 100.0),
        "pos_y": _float_value(w_raw.get("pos_y"), "watermark.pos_y", 8.0, 0.0, 100.0),
    }
    if watermark["enabled"] and watermark["mode"] == "text" and not watermark["text"]:
        raise BrandingValidationError("Watermark text must not be empty.")
    if watermark["enabled"] and watermark["mode"] == "image" and not watermark["asset_id"]:
        raise BrandingValidationError("Watermark logo asset is required.")

    a_raw = _dict_section(raw, "audio")
    audio: Dict[str, Any] = {
        "voice_volume_pct": _int_value(a_raw.get("voice_volume_pct"), "audio.voice_volume_pct", 100, 0, 200),
        "hook_sfx_enabled": _bool_value(a_raw.get("hook_sfx_enabled"), "audio.hook_sfx_enabled", False),
        "hook_sfx_asset_id": str(a_raw.get("hook_sfx_asset_id") or "").strip(),
        "hook_sfx_volume_pct": _int_value(a_raw.get("hook_sfx_volume_pct"), "audio.hook_sfx_volume_pct", 100, 0, 150),
    }
    if audio["hook_sfx_enabled"] and not audio["hook_sfx_asset_id"]:
        raise BrandingValidationError("Hook SFX asset is required.")

    s_raw = _dict_section(raw, "subtitle")
    subtitle_font = str(s_raw.get("font_id") or "").strip() or DEFAULT_SUBTITLE_FONT
    subtitle: Dict[str, Any] = {
        "enabled": _bool_value(s_raw.get("enabled"), "subtitle.enabled", True),
        "offset_seconds": _float_value(s_raw.get("offset_seconds"), "subtitle.offset_seconds", 0.0, -2.0, 2.0),
        "text_case": _choice_value(s_raw.get("text_case"), "subtitle.text_case", "original", TEXT_CASES),
        "font_id": subtitle_font,
        "font_size": _int_value(s_raw.get("font_size"), "subtitle.font_size", 56, 20, 96),
        "pos_y": _float_value(s_raw.get("pos_y"), "subtitle.pos_y", 84.0, 10.0, 95.0),
    }

    f_raw = _dict_section(raw, "filename")
    filename = {
        "prefix": sanitize_filename_part(f_raw.get("prefix")),
        "suffix": sanitize_filename_part(f_raw.get("suffix")),
    }

    return {
        "headline": headline,
        "watermark": watermark,
        "audio": audio,
        "subtitle": subtitle,
        "filename": filename,
    }


def is_custom_branding_active(cfg: Dict[str, Any]) -> bool:
    headline = cfg.get("headline") or {}
    watermark = cfg.get("watermark") or {}
    audio = cfg.get("audio") or {}
    subtitle = cfg.get("subtitle") or {}
    if headline.get("enabled") or watermark.get("enabled"):
        return True
    if int(audio.get("voice_volume_pct", 100)) != 100 or audio.get("hook_sfx_enabled"):
        return True
    if not bool(subtitle.get("enabled", True)):
        return True
    if abs(float(subtitle.get("offset_seconds", 0.0))) > 1e-9:
        return True
    if str(subtitle.get("text_case") or "original") != "original":
        return True
    if int(subtitle.get("font_size", 56)) != 56:
        return True
    if abs(float(subtitle.get("pos_y", 84.0)) - 84.0) > 1e-9:
        return True
    if str(subtitle.get("font_id") or DEFAULT_SUBTITLE_FONT) != DEFAULT_SUBTITLE_FONT:
        return True
    return False


def filename_rename_active(cfg: Dict[str, Any]) -> bool:
    filename = cfg.get("filename") or {}
    return bool(filename.get("prefix") or filename.get("suffix"))


def _resolve_font(font_id: str, resolver: Optional[Callable[[str], str]]) -> str:
    if resolver is not None:
        try:
            path = resolver(font_id)
        except Exception as exc:
            raise BrandingValidationError("Selected font was not found.") from exc
    else:
        from .branding_assets import resolve_font_path

        try:
            path = resolve_font_path(font_id)
        except Exception as exc:
            raise BrandingValidationError("Selected font was not found.") from exc
    if not path or not os.path.isfile(path):
        raise BrandingValidationError("Selected font was not found.")
    return path


def _find_emoji_font_path() -> Optional[str]:
    global _EMOJI_FONT_PATH, _EMOJI_FONT_PATH_RESOLVED
    if _EMOJI_FONT_PATH_RESOLVED:
        return _EMOJI_FONT_PATH
    _EMOJI_FONT_PATH_RESOLVED = True
    for candidate in _EMOJI_FONT_CANDIDATES:
        if os.path.isfile(candidate):
            _EMOJI_FONT_PATH = candidate
            return candidate
    _EMOJI_FONT_PATH = None
    return None


def _is_emoji_char(ch: str) -> bool:
    cp = ord(ch)
    return (
        0x1F000 <= cp <= 0x1FAFF
        or 0x2600 <= cp <= 0x27BF
        or 0x2300 <= cp <= 0x23FF
        or 0xFE0F == cp
        or 0x200D == cp
        or 0x1F1E6 <= cp <= 0x1F1FF
    )


def _split_runs(text: str) -> List[Tuple[str, bool]]:
    runs: List[Tuple[str, bool]] = []
    idx = 0
    while idx < len(text):
        ch = text[idx]
        if _is_emoji_char(ch):
            end = idx + 1
            while end < len(text) and _is_emoji_char(text[end]):
                end += 1
            runs.append((text[idx:end], True))
            idx = end
        else:
            end = idx + 1
            while end < len(text) and not _is_emoji_char(text[end]):
                end += 1
            runs.append((text[idx:end], False))
            idx = end
    return runs


def _load_emoji_font(path: str, target_size: int) -> Optional[Any]:
    preferred = _EMOJI_STRIKE_SIZES
    basename = os.path.basename(path).lower()
    if "notocoloremoji" in basename:
        preferred = [109]
    elif "apple color emoji" in basename:
        preferred = [32, 40, 48, 64, 96, 160]
    candidates = sorted(preferred, key=lambda s: (abs(s - target_size), s))
    for size in candidates:
        key = (path, size)
        if key in _EMOJI_FONT_CACHE:
            return _EMOJI_FONT_CACHE[key]
        try:
            font = ImageFont.truetype(path, size)
            probe = Image.new("RGBA", (max(32, int(size * 2)), max(32, int(size * 2))), (0, 0, 0, 0))
            draw = ImageDraw.Draw(probe)
            try:
                draw.text((0, 0), "🔥", font=font, embedded_color=True)
            except Exception:
                draw.text((0, 0), "🔥", font=font, fill="white")
            _EMOJI_FONT_CACHE[key] = font
            return font
        except Exception:
            continue
    _EMOJI_FONT_CACHE[(path, target_size)] = None
    return None


def _emoji_strip(run: str, target_size: int, emoji_path: Optional[str]) -> Optional[Image.Image]:
    if not emoji_path or not run:
        return None
    key = (emoji_path, run, target_size)
    if key in _EMOJI_STRIP_CACHE:
        return _EMOJI_STRIP_CACHE[key]
    font = _load_emoji_font(emoji_path, target_size)
    if font is None:
        _EMOJI_STRIP_CACHE[key] = None
        return None
    try:
        width = max(int(target_size * 2), int(math.ceil(font.getlength(run))) + int(target_size))
        canvas = Image.new("RGBA", (width, int(target_size * 2)), (0, 0, 0, 0))
        draw = ImageDraw.Draw(canvas)
        try:
            draw.text((0, 0), run, font=font, embedded_color=True)
        except Exception:
            draw.text((0, 0), run, font=font, fill="white")
        bbox = canvas.getbbox()
        if not bbox:
            _EMOJI_STRIP_CACHE[key] = None
            return None
        cropped = canvas.crop(bbox)
        target_h = max(1, int(round(target_size * 0.92)))
        target_w = max(1, int(round(cropped.width * target_h / max(1, cropped.height))))
        strip = cropped.resize((target_w, target_h), Image.Resampling.LANCZOS)
        _EMOJI_STRIP_CACHE[key] = strip
        return strip
    except Exception:
        _EMOJI_STRIP_CACHE[key] = None
        return None


def _measure_mixed(text: str, font: ImageFont.ImageFont, emoji_path: Optional[str], target_size: int) -> float:
    total = 0.0
    for run, is_emoji in _split_runs(text):
        if is_emoji:
            strip = _emoji_strip(run, target_size, emoji_path)
            if strip is not None:
                total += strip.width
                continue
        total += float(font.getlength(run))
    return total


def _render_text_run(
    run: str,
    font: ImageFont.ImageFont,
    line_h: int,
    fill: Tuple[int, int, int, int],
    stroke_width: int,
    stroke_fill: Tuple[int, int, int, int],
) -> Image.Image:
    pad = stroke_width + 2
    width = max(1, int(math.ceil(font.getlength(run)))) + 2 * pad
    height = line_h + 2 * pad
    image = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    ref = font.getbbox("Ag")
    ref_h = max(1, ref[3] - ref[1])
    ty = pad + max(0, (line_h - ref_h) // 2) - ref[1]
    draw.text(
        (pad, ty),
        run,
        font=font,
        fill=fill,
        stroke_width=stroke_width,
        stroke_fill=stroke_fill,
    )
    return image


def _render_mixed_line(
    text: str,
    font: ImageFont.ImageFont,
    emoji_path: Optional[str],
    target_size: int,
    fill: Tuple[int, int, int, int],
    stroke_width: int,
    stroke_fill: Tuple[int, int, int, int],
) -> Image.Image:
    line_h = max(1, int(round(target_size * 1.35)))
    pad = stroke_width + 2
    strips: List[Tuple[Image.Image, int]] = []
    total_w = 0
    for run, is_emoji in _split_runs(text):
        if is_emoji:
            emoji = _emoji_strip(run, target_size, emoji_path)
            if emoji is not None:
                y = pad + max(0, (line_h - emoji.height) // 2)
                strips.append((emoji, y))
                total_w += emoji.width
                continue
        strip = _render_text_run(run, font, line_h, fill, stroke_width, stroke_fill)
        strips.append((strip, 0))
        total_w += strip.width
    line = Image.new("RGBA", (max(1, total_w), line_h + 2 * pad), (0, 0, 0, 0))
    x = 0
    for strip, y in strips:
        line.alpha_composite(strip, (x, y))
        x += strip.width
    return line


def _wrap_lines(
    text: str,
    max_width: float,
    measure: Callable[[str], float],
    *,
    max_lines: Optional[int] = None,
    ellipsis: bool = True,
) -> List[str]:
    words = str(text or "").split()
    if not words:
        return []
    lines: List[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if not current or measure(candidate) <= max_width:
            current = candidate
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    if max_lines is not None and len(lines) > max_lines:
        lines = lines[:max_lines]
        ellipsis = True
        last = lines[-1]
    else:
        last = lines[-1] if lines else ""
    # Trim any line wider than the available width, including long unbroken words.
    for idx, line in enumerate(lines):
        if measure(line) <= max_width:
            continue
        suffix = "..." if ellipsis else ""
        trimmed = line
        while trimmed and measure(trimmed + suffix) > max_width:
            trimmed = trimmed[:-1]
        lines[idx] = (trimmed.rstrip() + suffix) if trimmed else suffix
    if not ellipsis:
        return lines
    # If we dropped words beyond max_lines, ensure the final line shows an ellipsis.
    if max_lines is not None and sum(len(w) for w in words) > sum(len(l.replace("...", "").replace(" ", "")) for l in lines):
        last = lines[-1]
        if not last.endswith("..."):
            trimmed = last
            while trimmed and measure(trimmed + "...") > max_width:
                trimmed = trimmed[:-1]
            lines[-1] = (trimmed.rstrip() + "...") if trimmed else "..."
    return lines


def _compose_lines(
    lines: List[str],
    font: ImageFont.ImageFont,
    emoji_path: Optional[str],
    target_size: int,
    fill: Tuple[int, int, int, int],
    stroke_width: int,
    stroke_fill: Tuple[int, int, int, int],
    *,
    align: str = "center",
) -> Image.Image:
    rendered = [
        _render_mixed_line(line, font, emoji_path, target_size, fill, stroke_width, stroke_fill)
        for line in lines
    ]
    max_w = max((img.width for img in rendered), default=1)
    total_h = sum(img.height for img in rendered) or 1
    canvas = Image.new("RGBA", (max_w, total_h), (0, 0, 0, 0))
    y = 0
    for img in rendered:
        if align == "center":
            x = max(0, (max_w - img.width) // 2)
        else:
            x = 0
        canvas.alpha_composite(img, (x, y))
        y += img.height
    return canvas


def headline_xy(
    image_w: int,
    image_h: int,
    cfg: Dict[str, Any],
    frame_w: int,
    frame_h: int,
) -> Tuple[int, int]:
    raw_x = frame_w * float(cfg.get("pos_x", 50.0)) / 100.0 - image_w / 2.0
    raw_y = frame_h * float(cfg.get("pos_y", 14.0)) / 100.0 - image_h / 2.0
    x = int(round(max(0.0, min(float(max(0, frame_w - image_w)), raw_x))))
    y = int(round(max(0.0, min(float(max(0, frame_h - image_h)), raw_y))))
    return x, y


def render_headline_png(
    text: str,
    cfg: Dict[str, Any],
    frame_w: int,
    frame_h: int,
    out_path: str,
    font_path: str,
) -> str:
    clean = _clean_text(text, MAX_HEADLINE_CHARS)
    if not clean:
        raise BrandingValidationError("Headline text is empty.")
    frame_w = max(1, int(frame_w))
    frame_h = max(1, int(frame_h))
    scale = min(frame_w, frame_h) / 1080.0
    target_size = max(14, int(round(int(cfg.get("font_size", 48)) * scale)))
    font = ImageFont.truetype(font_path, target_size)
    emoji_path = _find_emoji_font_path()
    bg_style = str(cfg.get("bg_style") or "pill_dark")
    pad_x = max(8, int(round(target_size * 0.55)))
    pad_y = max(5, int(round(target_size * 0.28)))
    max_content_w = max(40, int(round(frame_w * 0.88)) - 2 * pad_x)
    lines = _wrap_lines(
        clean,
        max_content_w,
        lambda value: _measure_mixed(value, font, emoji_path, target_size),
        max_lines=3,
        ellipsis=True,
    )
    if bg_style == "pill_light":
        fill: Tuple[int, int, int, int] = (18, 18, 22, 255)
        stroke_fill: Tuple[int, int, int, int] = (255, 255, 255, 0)
        stroke_width = 0
    else:
        fill = (255, 255, 255, 255)
        stroke_fill = (0, 0, 0, 255)
        stroke_width = max(1, target_size // 10) if bg_style == "none" else max(1, target_size // 14)
    content = _compose_lines(
        lines,
        font,
        emoji_path,
        target_size,
        fill,
        stroke_width,
        stroke_fill,
        align="center",
    )
    banner = Image.new("RGBA", (content.width + 2 * pad_x, content.height + 2 * pad_y), (0, 0, 0, 0))
    if bg_style in ("pill_dark", "pill_light"):
        bg_color = (10, 10, 14, 180) if bg_style == "pill_dark" else (255, 255, 255, 228)
        radius = max(6, min(banner.height // 2, int(banner.height * 0.32)))
        ImageDraw.Draw(banner).rounded_rectangle(
            (0, 0, banner.width - 1, banner.height - 1),
            radius=radius,
            fill=bg_color,
        )
    banner.alpha_composite(content, (pad_x, pad_y))
    banner.save(out_path, format="PNG")
    return out_path


def watermark_xy(
    image_w: int,
    image_h: int,
    cfg: Dict[str, Any],
    frame_w: int,
    frame_h: int,
) -> Tuple[int, int]:
    mx = max(1, int(round(frame_w * 0.04)))
    my = max(1, int(round(frame_h * 0.04)))
    preset = str(cfg.get("preset") or "top_right")
    max_x = max(0, frame_w - image_w)
    max_y = max(0, frame_h - image_h)
    if preset == "custom":
        x = int(round(frame_w * float(cfg.get("pos_x", 88.0)) / 100.0))
        y = int(round(frame_h * float(cfg.get("pos_y", 8.0)) / 100.0))
    else:
        if "left" in preset:
            x = mx
        elif "right" in preset:
            x = frame_w - image_w - mx
        else:
            x = (frame_w - image_w) // 2
        if preset.startswith("top_"):
            y = my
        elif preset.startswith("bottom_"):
            y = frame_h - image_h - my
        elif preset.startswith("middle_"):
            y = (frame_h - image_h) // 2
        else:
            x = (frame_w - image_w) // 2
            y = (frame_h - image_h) // 2
    return max(0, min(max_x, int(round(x)))), max(0, min(max_y, int(round(y))))


def _apply_opacity(image: Image.Image, opacity_pct: int) -> Image.Image:
    opacity = max(0.0, min(100.0, float(opacity_pct))) / 100.0
    rgba = image.convert("RGBA")
    alpha = rgba.getchannel("A")
    lut = [int(value * opacity) for value in range(256)]
    rgba.putalpha(alpha.point(lut))
    return rgba


def render_watermark_png(
    cfg: Dict[str, Any],
    frame_w: int,
    frame_h: int,
    out_path: str,
    *,
    font_path: Optional[str] = None,
    logo_path: Optional[str] = None,
) -> str:
    frame_w = max(1, int(frame_w))
    frame_h = max(1, int(frame_h))
    scale_pct = float(cfg.get("scale_pct", 18.0))
    mode = str(cfg.get("mode") or "image")
    if mode == "image":
        if not logo_path or not os.path.isfile(logo_path):
            raise BrandingValidationError("Selected watermark logo was not found. Please upload it again.")
        logo = Image.open(logo_path).convert("RGBA")
        target_w = max(1, min(frame_w, int(round(frame_w * scale_pct / 100.0))))
        target_h = max(1, int(round(logo.height * target_w / max(1, logo.width))))
        if target_h > frame_h:
            target_w = max(1, int(round(target_w * frame_h / target_h)))
            target_h = frame_h
        image = logo.resize((target_w, target_h), Image.Resampling.LANCZOS)
    else:
        text = _clean_text(cfg.get("text"), 60)
        if not text:
            raise BrandingValidationError("Watermark text must not be empty.")
        if not font_path:
            raise BrandingValidationError("Selected font was not found.")
        target_size = max(12, int(round(min(frame_w, frame_h) * (scale_pct / 100.0) * 0.45)))
        font = ImageFont.truetype(font_path, target_size)
        stroke = max(1, target_size // 12)
        pad = stroke + 4
        width = max(1, int(math.ceil(font.getlength(text)))) + 2 * pad
        height = target_size + 2 * pad
        image = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        ref = font.getbbox("Ag")
        ty = pad + max(0, (target_size - (ref[3] - ref[1])) // 2) - ref[1]
        draw.text((pad, ty), text, font=font, fill=(255, 255, 255, 255), stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
        max_w = max(1, int(round(frame_w * 0.92)))
        if image.width > max_w:
            new_h = max(1, int(round(image.height * max_w / image.width)))
            image = image.resize((max_w, new_h), Image.Resampling.LANCZOS)
    image = _apply_opacity(image, int(cfg.get("opacity_pct", 70)))
    image.save(out_path, format="PNG")
    return out_path


def _span_tuple(span: Any) -> Tuple[float, float]:
    if isinstance(span, dict):
        start = float(span.get("start", 0.0))
        end = float(span.get("end", start))
    else:
        start = float(span[0])
        end = float(span[1])
    return start, end


def build_subtitle_cues(
    transcript_segments: Optional[List[Dict[str, Any]]],
    clip_spans: Sequence[Any],
    clip_durations: Optional[Sequence[float]],
    subtitle_cfg: Dict[str, Any],
) -> List[Dict[str, Any]]:
    segments = [seg for seg in (transcript_segments or []) if isinstance(seg, dict)]
    spans = [_span_tuple(span) for span in (clip_spans or [])]
    durations: List[float] = []
    for idx, (start, end) in enumerate(spans):
        duration = 0.0
        if clip_durations is not None and idx < len(clip_durations):
            try:
                duration = float(clip_durations[idx] or 0.0)
            except (TypeError, ValueError):
                duration = 0.0
        if not math.isfinite(duration) or duration <= 0:
            duration = max(0.05, end - start)
        durations.append(duration)
    offset = float(subtitle_cfg.get("offset_seconds", 0.0))
    case_mode = str(subtitle_cfg.get("text_case") or "original")
    cues: List[Dict[str, Any]] = []
    acc = 0.0
    for clip_idx, (span_start, span_end) in enumerate(spans):
        clip_dur = durations[clip_idx]
        local: List[Dict[str, Any]] = []
        for seg in sorted(segments, key=lambda s: float(s.get("start") or 0.0)):
            try:
                seg_start = float(seg.get("start") or 0.0)
                seg_end = float(seg.get("end") or seg_start)
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(seg_start) and math.isfinite(seg_end)):
                continue
            if seg_end <= span_start or seg_start >= span_end:
                continue
            start = max(seg_start, span_start) - span_start
            end = min(seg_end, span_end) - span_start
            text = _clean_text(seg.get("text"), 1000)
            if text and end > start:
                local.append({"start": start, "end": end, "text": text})
        local.sort(key=lambda cue: cue["start"])
        shifted: List[Dict[str, Any]] = []
        for cue in local:
            start = max(0.0, cue["start"] + offset)
            end = min(clip_dur, cue["end"] + offset)
            if end <= start + 0.05:
                continue
            text = apply_text_case(cue["text"], case_mode).strip()
            if not text:
                continue
            shifted.append({"start": start, "end": end, "text": text})
        shifted.sort(key=lambda cue: cue["start"])
        for current, following in zip(shifted, shifted[1:]):
            if current["end"] > following["start"]:
                current["end"] = following["start"]
        for cue in shifted:
            if cue["end"] <= cue["start"] + 0.05:
                continue
            cues.append({
                "start": round(acc + cue["start"], 3),
                "end": round(acc + cue["end"], 3),
                "text": cue["text"],
            })
        acc += clip_dur
    return cues


def render_custom_subtitle_cues(
    cues: List[Dict[str, Any]],
    subtitle_cfg: Dict[str, Any],
    frame_w: int,
    frame_h: int,
    out_dir: str,
    font_path: str,
) -> List[Tuple[float, float, str]]:
    frame_w = max(1, int(frame_w))
    frame_h = max(1, int(frame_h))
    os.makedirs(out_dir, exist_ok=True)
    scaled_size = max(10, int(round(int(subtitle_cfg.get("font_size", 56)) * (frame_w / 1080.0))))
    font = ImageFont.truetype(font_path, scaled_size)
    emoji_path = _find_emoji_font_path()
    stroke_width = max(1, scaled_size // 10)
    max_width = frame_w * 0.90
    rendered: List[Tuple[float, float, str]] = []
    for cue in cues:
        text = _clean_text(cue.get("text"), 2000)
        start = float(cue.get("start", 0.0))
        end = float(cue.get("end", start))
        if not text or end <= start + 0.05:
            continue
        all_lines = _wrap_lines(
            text,
            max_width,
            lambda value: _measure_mixed(value, font, emoji_path, scaled_size),
            max_lines=None,
            ellipsis=False,
        )
        screens = [all_lines[i:i + 2] for i in range(0, len(all_lines), 2)]
        total_chars = sum(len(line) for line in all_lines) or 1
        duration = end - start
        screen_start = start
        for screen in screens:
            screen_end = screen_start + duration * sum(len(line) for line in screen) / total_chars
            image = _compose_lines(
                screen,
                font,
                emoji_path,
                scaled_size,
                (255, 255, 255, 255),
                stroke_width,
                (0, 0, 0, 255),
                align="center",
            )
            path = os.path.join(out_dir, f"cue_{len(rendered):04d}.png")
            image.save(path, format="PNG")
            rendered.append((round(screen_start, 3), round(screen_end, 3), path))
            screen_start = screen_end
    return rendered


def subtitle_xy(
    image_w: int,
    image_h: int,
    cfg: Dict[str, Any],
    frame_w: int,
    frame_h: int,
) -> Tuple[int, int]:
    raw_y = frame_h * float(cfg.get("pos_y", 84.0)) / 100.0 - image_h / 2.0
    x = int(round(max(0.0, min(float(max(0, frame_w - image_w)), (frame_w - image_w) / 2.0))))
    y = int(round(max(0.0, min(float(max(0, frame_h - image_h)), raw_y))))
    return x, y


def build_audio_filtergraph(
    audio_cfg: Dict[str, Any],
    *,
    has_audio: bool,
    sfx_input_index: int,
    clip_duration: float,
) -> Tuple[List[str], Optional[str], bool]:
    voice_pct = int(audio_cfg.get("voice_volume_pct", 100))
    sfx_enabled = bool(audio_cfg.get("hook_sfx_enabled"))
    sfx_pct = int(audio_cfg.get("hook_sfx_volume_pct", 100))
    parts: List[str] = []
    duration = max(0.05, float(clip_duration or 0.0))
    if not has_audio and not sfx_enabled:
        return parts, None, False
    if has_audio:
        chain = "[0:a]aformat=sample_rates=48000:channel_layouts=stereo"
        if voice_pct != 100:
            chain += f",volume={voice_pct / 100.0:.2f}"
        if voice_pct > 100:
            chain += ",alimiter=limit=0.95:attack=5:release=50"
        chain += "[base]"
        parts.append(chain)
    else:
        parts.append(
            "anullsrc=r=48000:cl=stereo,"
            f"atrim=start=0:end={duration:.3f},asetpts=PTS-STARTPTS[base]"
        )
    if sfx_enabled:
        sfx_duration = min(15.0, duration)
        parts.append(
            f"[{sfx_input_index}:a]atrim=start=0:end={sfx_duration:.3f},"
            "asetpts=PTS-STARTPTS,"
            "aformat=sample_rates=48000:channel_layouts=stereo,"
            f"volume={sfx_pct / 100.0:.2f}[sfx]"
        )
        parts.append(
            "[base][sfx]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            "alimiter=limit=0.95[aud]"
        )
        return parts, "aud", True
    return parts, "base", False


def _probe_frame_size(path: str) -> Optional[Tuple[int, int]]:
    if not shutil.which("ffprobe"):
        return None
    try:
        import subprocess

        res = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height",
                "-of", "csv=s=x:p=0", path,
            ],
            capture_output=True, text=True, timeout=8, check=False,
        )
        if res.returncode == 0:
            raw = (res.stdout or "").strip().splitlines()
            if raw:
                w_s, h_s = raw[-1].strip().split("x")[:2]
                w, h = int(w_s), int(h_s)
                if w > 0 and h > 0:
                    return w, h
    except Exception:
        pass
    return None


def _probe_media_duration(path: str) -> float:
    if not shutil.which("ffprobe"):
        return 0.0
    try:
        import subprocess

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


def build_postprocess_command(
    video_path: str,
    out_path: str,
    *,
    overlays: List[Dict[str, Any]],
    audio_cfg: Dict[str, Any],
    clip_duration: float,
    has_audio: bool,
    sfx_path: Optional[str],
    script_path: Optional[str],
    encoder_flags: List[str],
) -> Tuple[List[str], str, bool]:
    overlay_count = len(overlays)
    sfx_enabled = bool(audio_cfg.get("hook_sfx_enabled"))
    sfx_input_index = 1 + overlay_count
    audio_parts, audio_label, _ = build_audio_filtergraph(
        audio_cfg,
        has_audio=has_audio,
        sfx_input_index=sfx_input_index,
        clip_duration=clip_duration,
    )
    graph_parts: List[str] = ["[0:v]setpts=PTS-STARTPTS[v0]"]
    current = "v0"
    for idx, overlay in enumerate(overlays, start=1):
        enable = ""
        if overlay.get("start") is not None and overlay.get("end") is not None:
            enable = f":enable='between(t,{float(overlay['start']):.3f},{float(overlay['end']):.3f})'"
        graph_parts.append(
            f"[{current}][{idx}:v]overlay=x={int(overlay['x'])}:y={int(overlay['y'])}{enable}[v{idx}]"
        )
        current = f"v{idx}"
    if current == "v0":
        graph_parts = ["[0:v]setpts=PTS-STARTPTS[vout]"]
        video_out = "vout"
    else:
        graph_parts.append(f"[{current}]null[vout]")
        video_out = "vout"
    graph_parts.extend(audio_parts)
    graph = ";".join(graph_parts)

    use_script = overlay_count > MAX_INLINE_OVERLAYS
    cmd: List[str] = ["ffmpeg", "-y", "-loglevel", "error", "-i", video_path]
    for overlay in overlays:
        cmd.extend(["-i", overlay["path"]])
    if sfx_enabled:
        if not sfx_path:
            raise BrandingValidationError("Selected Hook SFX was not found. Please upload it again.")
        cmd.extend(["-i", sfx_path])
    if use_script:
        if not script_path:
            raise RuntimeError("Filter script path is required for large overlay graphs.")
        with open(script_path, "w", encoding="utf-8") as fh:
            fh.write(graph)
        cmd.extend(["-filter_complex_script", script_path])
    else:
        cmd.extend(["-filter_complex", graph])
    cmd.extend(["-map", f"[{video_out}]"])
    if audio_label:
        cmd.extend(["-map", f"[{audio_label}]"])
    else:
        cmd.append("-an")
    cmd.extend(encoder_flags)
    if audio_label:
        cmd.extend(["-c:a", "aac", "-b:a", "192k"])
    cmd.extend(["-pix_fmt", "yuv420p", "-movflags", "+faststart", out_path])
    return cmd, graph, use_script


def apply_branding_postprocess(
    video_path: str,
    out_path: str,
    branding: Dict[str, Any],
    *,
    title: str = "",
    clip_start: float = 0.0,
    clip_end: Optional[float] = None,
    clip_duration: Optional[float] = None,
    subtitle_spans: Optional[Sequence[Any]] = None,
    transcript_segments: Optional[List[Dict[str, Any]]] = None,
    mode: str = "individual",
    frame_w: Optional[int] = None,
    frame_h: Optional[int] = None,
    logo_path: Optional[str] = None,
    sfx_path: Optional[str] = None,
    font_resolver: Optional[Callable[[str], str]] = None,
    has_audio: Optional[bool] = None,
    cancel_event: Any = None,
) -> Dict[str, Any]:
    cfg = normalize_branding(branding)
    headline_cfg = cfg["headline"]
    watermark_cfg = cfg["watermark"]
    audio_cfg = cfg["audio"]
    subtitle_cfg = cfg["subtitle"]

    probed = _probe_frame_size(video_path)
    if probed:
        frame_w, frame_h = probed
    frame_w = int(frame_w or 1080)
    frame_h = int(frame_h or 1920)
    if clip_duration is None:
        end = float(clip_end) if clip_end is not None else 0.0
        start = float(clip_start or 0.0)
        clip_duration = (end - start) if end > start else _probe_media_duration(video_path)
    clip_duration = max(0.05, float(clip_duration or 0.0)) if clip_duration else _probe_media_duration(video_path) or 1.0

    temp_root = os.path.join(
        os.path.dirname(os.path.abspath(out_path)),
        f".branding_{uuid.uuid4().hex[:10]}",
    )
    os.makedirs(temp_root, exist_ok=True)
    overlays: List[Dict[str, Any]] = []
    burned_captions = False
    try:
        if subtitle_cfg["enabled"] and transcript_segments:
            spans = list(subtitle_spans) if subtitle_spans is not None else [
                (float(clip_start or 0.0), float(clip_end if clip_end is not None else float(clip_start or 0.0) + clip_duration))
            ]
            durations = None
            if subtitle_spans is not None and spans and isinstance(spans[0], dict):
                durations = [float(span.get("duration") or 0.0) for span in spans]
            cues = build_subtitle_cues(transcript_segments, spans, durations, subtitle_cfg)
            if cues:
                font_path = _resolve_font(subtitle_cfg["font_id"], font_resolver)
                rendered = render_custom_subtitle_cues(
                    cues, subtitle_cfg, frame_w, frame_h, temp_root, font_path
                )
                burned_captions = bool(rendered)
                for start, end, path in rendered:
                    with Image.open(path) as img:
                        w, h = img.size
                    x, y = subtitle_xy(w, h, subtitle_cfg, frame_w, frame_h)
                    overlays.append({"path": path, "x": x, "y": y, "start": start, "end": end})

        if headline_cfg["enabled"]:
            headline_text = compose_headline_text(title, headline_cfg)
            if headline_text:
                font_path = _resolve_font(headline_cfg["font_id"], font_resolver)
                headline_path = os.path.join(temp_root, "headline.png")
                render_headline_png(headline_text, headline_cfg, frame_w, frame_h, headline_path, font_path)
                with Image.open(headline_path) as img:
                    w, h = img.size
                x, y = headline_xy(w, h, headline_cfg, frame_w, frame_h)
                duration_mode = headline_cfg["duration_mode"]
                if duration_mode == "entire":
                    start, end = None, None
                else:
                    limit_s = 5.0 if duration_mode == "5s" else 10.0
                    start, end = 0.0, min(limit_s, clip_duration)
                overlays.append({
                    "path": headline_path,
                    "x": x,
                    "y": y,
                    "start": start,
                    "end": end,
                })

        if watermark_cfg["enabled"]:
            if watermark_cfg["mode"] == "image":
                if not logo_path:
                    from .branding_assets import validate_watermark_asset

                    try:
                        logo_path = validate_watermark_asset(watermark_cfg["asset_id"])
                    except Exception as exc:
                        raise BrandingValidationError(
                            "Selected watermark logo was not found. Please upload it again."
                        ) from exc
                font_path = None
            else:
                font_path = _resolve_font(watermark_cfg["font_id"], font_resolver)
            watermark_path = os.path.join(temp_root, "watermark.png")
            render_watermark_png(
                watermark_cfg,
                frame_w,
                frame_h,
                watermark_path,
                font_path=font_path,
                logo_path=logo_path,
            )
            with Image.open(watermark_path) as img:
                w, h = img.size
            x, y = watermark_xy(w, h, watermark_cfg, frame_w, frame_h)
            overlays.append({"path": watermark_path, "x": x, "y": y, "start": None, "end": None})

        if sfx_path is None and audio_cfg.get("hook_sfx_enabled"):
            from .branding_assets import validate_sfx_asset

            try:
                sfx_path = validate_sfx_asset(audio_cfg["hook_sfx_asset_id"])
            except Exception as exc:
                raise BrandingValidationError("Selected Hook SFX was not found. Please upload it again.") from exc
        if has_audio is None:
            has_audio = bool(_probe_has_audio(video_path))
        script_path = os.path.join(temp_root, "filter_complex.txt")
        cmd, graph, used_script = build_postprocess_command(
            video_path,
            out_path,
            overlays=overlays,
            audio_cfg=audio_cfg,
            clip_duration=clip_duration,
            has_audio=bool(has_audio),
            sfx_path=sfx_path,
            script_path=script_path,
            encoder_flags=_get_encoder_flags(),
        )
        timeout = max(60.0, float(clip_duration) * 4.0 + 120.0)
        _run_ffmpeg(cmd, timeout=timeout, cancel_event=cancel_event)
        if not os.path.isfile(out_path) or os.path.getsize(out_path) <= 0:
            raise RuntimeError("Branding post-processing produced no output.")
        return {
            "branding_applied": True,
            "burned_captions": burned_captions,
            "overlay_count": len(overlays),
            "used_filter_script": used_script,
            "mode": mode,
        }
    finally:
        if os.path.isdir(temp_root):
            shutil.rmtree(temp_root, ignore_errors=True)
