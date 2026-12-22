# SPDX-License-Identifier: AGPL-3.0-or-later
# This file is part of Luna. See LICENSE and NOTICE at the repository root.
#
# Branding asset management concepts are adapted from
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

"""Isolated local asset storage for /analyze branding and audio controls."""

import importlib
import io
import json
import os
import re
import shutil
import subprocess
import threading
import uuid
import warnings
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageFont, ImageOps, UnidentifiedImageError

ASSETS_DIRNAME = "_assets"
INDEX_FILENAME = "index.json"
ASSET_ID_RE = re.compile(r"^[a-z0-9_]{8,40}$")
MAX_WATERMARK_BYTES = 5 * 1024 * 1024
MAX_SFX_BYTES = 5 * 1024 * 1024
MAX_FONT_BYTES = 10 * 1024 * 1024
MAX_IMAGE_DIMENSION = 4096
MAX_IMAGE_PIXELS = 25_000_000
MAX_SFX_DURATION_S = 15.0

WATERMARK_EXTS = frozenset({".png", ".webp", ".jpg", ".jpeg"})
SFX_EXTS = frozenset({".mp3", ".wav", ".m4a", ".ogg"})
FONT_EXTS = frozenset({".ttf", ".otf"})
UNSUPPORTED_FONT_EXTS = frozenset({".woff", ".woff2"})

KIND_DIRS = {
    "watermark": "watermarks",
    "sfx": "sfx",
    "fonts": "fonts",
}
KIND_LABEL = {
    "watermark": "watermark",
    "sfx": "sfx",
    "fonts": "fonts",
}

_SFX_MIME = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
}
_FONT_MIME = {
    ".ttf": "font/ttf",
    ".otf": "font/otf",
}

BUNDLED_FONTS: List[Dict[str, str]] = [
    {"asset_id": "bundled:anton", "name": "Anton", "filename": "Anton-Regular.ttf"},
    {"asset_id": "bundled:bebas_neue", "name": "Bebas Neue", "filename": "BebasNeue-Regular.ttf"},
    {"asset_id": "bundled:montserrat_bold", "name": "Montserrat Bold", "filename": "Montserrat-Bold.ttf"},
    {"asset_id": "bundled:montserrat", "name": "Montserrat", "filename": "Montserrat-Regular.ttf"},
    {"asset_id": "bundled:poppins_bold", "name": "Poppins Bold", "filename": "Poppins-Bold.ttf"},
    {"asset_id": "bundled:poppins_extrabold", "name": "Poppins ExtraBold", "filename": "Poppins-ExtraBold.ttf"},
]
_BUNDLED_BY_ID = {item["asset_id"]: item for item in BUNDLED_FONTS}

_INDEX_LOCK = threading.RLock()


class AssetValidationError(ValueError):
    """Invalid branding asset input."""


class AssetNotFoundError(LookupError):
    """Branding asset does not exist."""


def _app_module():
    return importlib.import_module("luna.app")


def _output_dir() -> str:
    return str(_app_module().OUTPUT_DIR)


def _analyses_root() -> str:
    return os.path.join(_output_dir(), "_analyses")


def assets_root() -> str:
    return os.path.join(_analyses_root(), ASSETS_DIRNAME)


def _kind_dir(kind: str) -> str:
    key = str(kind or "").strip().lower()
    if key == "watermarks":
        key = "watermark"
    elif key in ("font", "fonts"):
        key = "fonts"
    folder = KIND_DIRS.get(key)
    if not folder:
        raise AssetValidationError("Unsupported asset kind.")
    return os.path.join(assets_root(), folder)


def _index_path() -> str:
    return os.path.join(assets_root(), INDEX_FILENAME)


def _is_inside(path: str, root: str) -> bool:
    target = os.path.realpath(os.path.abspath(path))
    base = os.path.realpath(os.path.abspath(root))
    try:
        return os.path.commonpath([base, target]) == base
    except ValueError:
        return False


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _empty_index() -> Dict[str, List[Dict[str, Any]]]:
    return {"watermarks": [], "sfx": [], "fonts": []}


def _load_index_unlocked() -> Dict[str, List[Dict[str, Any]]]:
    path = _index_path()
    if not os.path.isfile(path):
        return _empty_index()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, json.JSONDecodeError):
        return _empty_index()
    out = _empty_index()
    if isinstance(data, dict):
        for key in out:
            items = data.get(key)
            if isinstance(items, list):
                out[key] = [item for item in items if isinstance(item, dict) and item.get("asset_id")]
    return out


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


def _save_index_unlocked(index: Dict[str, List[Dict[str, Any]]]) -> None:
    _atomic_write_json(_index_path(), index)


def _clean_filename(raw: str, fallback: str = "asset") -> str:
    name = str(raw or "").replace("\\", "/").split("/")[-1]
    name = "".join(ch if ord(ch) >= 32 and ord(ch) != 127 else " " for ch in name).strip()
    name = name[:200].strip(" .")
    return name or fallback


def _new_asset_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _normalize_asset_id(asset_id: str) -> str:
    value = str(asset_id or "").strip()
    if not ASSET_ID_RE.fullmatch(value):
        raise AssetValidationError("Invalid asset ID.")
    return value


def _font_dir() -> str:
    return os.path.join(assets_root(), "fonts")


def _bundled_font_records() -> List[Dict[str, Any]]:
    font_root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "fonts")
    records: List[Dict[str, Any]] = []
    for item in BUNDLED_FONTS:
        path = os.path.join(font_root, item["filename"])
        size = 0
        try:
            size = os.path.getsize(path)
        except OSError:
            pass
        records.append({
            "asset_id": item["asset_id"],
            "font_id": item["asset_id"],
            "kind": "font",
            "name": item["name"],
            "filename": item["filename"],
            "format": "ttf",
            "size_bytes": size,
            "url": f"/assets/fonts/{item['filename']}",
            "builtin": True,
        })
    return records


def _public_record(record: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(record)
    if out.get("kind") == "font":
        out["font_id"] = out.get("asset_id")
    return out


def list_assets() -> Dict[str, Any]:
    with _INDEX_LOCK:
        index = _load_index_unlocked()
    return {
        "fonts": _bundled_font_records() + [_public_record(r) for r in index["fonts"]],
        "watermarks": [_public_record(r) for r in index["watermarks"]],
        "sfx": [_public_record(r) for r in index["sfx"]],
    }


def resolve_font_path(font_id: str) -> str:
    value = str(font_id or "").strip()
    if value in _BUNDLED_BY_ID:
        item = _BUNDLED_BY_ID[value]
        font_root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "fonts")
        path = os.path.join(font_root, item["filename"])
        if not os.path.isfile(path):
            raise AssetNotFoundError("Selected font was not found.")
        return path
    aid = _normalize_asset_id(value)
    with _INDEX_LOCK:
        index = _load_index_unlocked()
        record = next((r for r in index["fonts"] if r.get("asset_id") == aid), None)
    if not record:
        raise AssetNotFoundError("Selected font was not found.")
    path = os.path.join(_font_dir(), os.path.basename(str(record.get("stored_filename") or f"{aid}.{record.get('format') or 'ttf'}")))
    if not _is_inside(path, _font_dir()) or not os.path.isfile(path):
        raise AssetNotFoundError("Selected font was not found.")
    return path


def _index_key(kind: str) -> str:
    key = str(kind or "").strip().lower()
    if key in ("fonts", "font"):
        return "fonts"
    if key in ("watermarks", "watermark"):
        return "watermarks"
    if key == "sfx":
        return "sfx"
    raise AssetValidationError("Unsupported asset kind.")


def _find_record(index: Dict[str, List[Dict[str, Any]]], kind: str, asset_id: str) -> Tuple[Optional[Dict[str, Any]], Optional[int]]:
    key = _index_key(kind)
    if key not in index:
        return None, None
    for idx, record in enumerate(index[key]):
        if record.get("asset_id") == asset_id:
            return record, idx
    return None, None


def validate_watermark_asset(asset_id: str) -> str:
    aid = _normalize_asset_id(asset_id)
    with _INDEX_LOCK:
        record, _ = _find_record(_load_index_unlocked(), "watermark", aid)
    if not record:
        raise AssetNotFoundError("Selected watermark logo was not found. Please upload it again.")
    path = os.path.join(_kind_dir("watermark"), f"{aid}.png")
    if not _is_inside(path, _kind_dir("watermark")) or not os.path.isfile(path):
        raise AssetNotFoundError("Selected watermark logo was not found. Please upload it again.")
    return path


def validate_sfx_asset(asset_id: str) -> str:
    aid = _normalize_asset_id(asset_id)
    with _INDEX_LOCK:
        record, _ = _find_record(_load_index_unlocked(), "sfx", aid)
    if not record:
        raise AssetNotFoundError("Selected Hook SFX was not found. Please upload it again.")
    stored = os.path.basename(str(record.get("stored_filename") or ""))
    path = os.path.join(_kind_dir("sfx"), stored)
    if not stored or not _is_inside(path, _kind_dir("sfx")) or not os.path.isfile(path):
        raise AssetNotFoundError("Selected Hook SFX was not found. Please upload it again.")
    return path


def _validate_image_upload(data: bytes, ext: str) -> Tuple[Image.Image, int, int]:
    if ext not in WATERMARK_EXTS:
        raise AssetValidationError("Watermark logo must be a PNG, WebP, JPG, or JPEG image.")
    if not data:
        raise AssetValidationError("Watermark logo file is empty.")
    if len(data) > MAX_WATERMARK_BYTES:
        raise AssetValidationError("Watermark logo must be 5 MB or smaller.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            probe = Image.open(io.BytesIO(data))
            width, height = probe.size
            if width <= 0 or height <= 0 or width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION:
                raise AssetValidationError("Watermark logo dimensions must be 4096px or smaller.")
            if width * height > MAX_IMAGE_PIXELS:
                raise AssetValidationError("Watermark logo exceeds the 25 megapixel limit.")
            probe.verify()
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            image = Image.open(io.BytesIO(data))
            if image.format not in ("PNG", "WEBP", "JPEG"):
                raise AssetValidationError("Watermark logo must be a PNG, WebP, JPG, or JPEG image.")
            image.seek(0)
            image = ImageOps.exif_transpose(image)
            rgba = image.convert("RGBA")
    except AssetValidationError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Warning, Image.DecompressionBombError) as exc:
        raise AssetValidationError("Invalid or corrupted image file.") from exc
    return rgba, int(width), int(height)


def upload_watermark(filename: str, data: bytes) -> Dict[str, Any]:
    name = _clean_filename(filename, "watermark.png")
    ext = os.path.splitext(name)[1].lower()
    if ext == ".svg":
        raise AssetValidationError("SVG files are not supported for watermark logos.")
    rgba, width, height = _validate_image_upload(data, ext)
    with _INDEX_LOCK:
        aid = _new_asset_id("wm")
        target_dir = _kind_dir("watermark")
        os.makedirs(target_dir, exist_ok=True)
        target = os.path.join(target_dir, f"{aid}.png")
        if not _is_inside(target, target_dir):
            raise AssetValidationError("Invalid watermark path.")
        try:
            rgba.save(target, format="PNG")
        except Exception as exc:
            if os.path.exists(target):
                try:
                    os.remove(target)
                except OSError:
                    pass
            raise AssetValidationError("Invalid or corrupted image file.") from exc
        index = _load_index_unlocked()
        record = {
            "asset_id": aid,
            "kind": "watermark",
            "filename": name,
            "width": int(width),
            "height": int(height),
            "size_bytes": len(data),
            "url": f"/api/analyze/assets/watermark/{aid}/file",
            "stored_filename": f"{aid}.png",
            "created_at": _now_iso(),
        }
        index["watermarks"].append(record)
        _save_index_unlocked(index)
    return _public_record(record)


def _has_valid_magic(data: bytes, ext: str) -> bool:
    if ext == ".wav":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    if ext == ".ogg":
        return data.startswith(b"OggS")
    if ext == ".m4a":
        return len(data) >= 12 and data[4:8] == b"ftyp"
    if ext == ".mp3":
        if data.startswith(b"ID3"):
            return True
        return len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0
    return False


def _probe_audio_duration(path: str) -> Optional[float]:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        res = subprocess.run(
            [
                ffprobe, "-v", "error", "-select_streams", "a:0",
                "-show_entries", "stream=codec_type:format=duration",
                "-of", "json", path,
            ],
            capture_output=True, text=True, timeout=8, check=False,
        )
    except Exception:
        return None
    if res.returncode != 0:
        raise AssetValidationError("Invalid or corrupted audio file.")
    try:
        payload = json.loads(res.stdout or "{}")
    except ValueError:
        payload = {}
    streams = payload.get("streams") or []
    if not any(isinstance(s, dict) and s.get("codec_type") == "audio" for s in streams):
        raise AssetValidationError("Invalid or corrupted audio file.")
    try:
        duration = float((payload.get("format") or {}).get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        raise AssetValidationError("Invalid or corrupted audio file.")
    return duration


def upload_sfx(filename: str, data: bytes) -> Dict[str, Any]:
    name = _clean_filename(filename, "hook.mp3")
    ext = os.path.splitext(name)[1].lower()
    if ext not in SFX_EXTS:
        raise AssetValidationError("Hook SFX must be an MP3, WAV, M4A, or OGG file.")
    if not data:
        raise AssetValidationError("Hook SFX file is empty.")
    if len(data) > MAX_SFX_BYTES:
        raise AssetValidationError("Hook SFX must be 5 MB or smaller.")
    if not _has_valid_magic(data, ext):
        raise AssetValidationError("Invalid or corrupted audio file.")
    with _INDEX_LOCK:
        aid = _new_asset_id("sfx")
        target_dir = _kind_dir("sfx")
        os.makedirs(target_dir, exist_ok=True)
        stored_name = f"{aid}{ext}"
        target = os.path.join(target_dir, stored_name)
        if not _is_inside(target, target_dir):
            raise AssetValidationError("Invalid SFX path.")
        try:
            with open(target, "wb") as fh:
                fh.write(data)
            duration = _probe_audio_duration(target)
            if duration is not None and duration > MAX_SFX_DURATION_S + 1e-9:
                raise AssetValidationError("Hook SFX must be 15 seconds or shorter.")
        except Exception:
            if os.path.exists(target):
                try:
                    os.remove(target)
                except OSError:
                    pass
            raise
        index = _load_index_unlocked()
        record = {
            "asset_id": aid,
            "kind": "sfx",
            "filename": name,
            "duration": round(float(duration), 3) if duration is not None else 0.0,
            "size_bytes": len(data),
            "url": f"/api/analyze/assets/sfx/{aid}/file",
            "stored_filename": stored_name,
            "created_at": _now_iso(),
        }
        index["sfx"].append(record)
        _save_index_unlocked(index)
    return _public_record(record)


def upload_font(filename: str, data: bytes) -> Dict[str, Any]:
    name = _clean_filename(filename, "font.ttf")
    ext = os.path.splitext(name)[1].lower()
    if ext in UNSUPPORTED_FONT_EXTS:
        raise AssetValidationError("Unsupported font format. Please upload a .ttf or .otf file.")
    if ext not in FONT_EXTS:
        raise AssetValidationError("Unsupported font format. Please upload a .ttf or .otf file.")
    if not data:
        raise AssetValidationError("Font file is empty.")
    if len(data) > MAX_FONT_BYTES:
        raise AssetValidationError("Font file must be 10 MB or smaller.")
    with _INDEX_LOCK:
        aid = _new_asset_id("font")
        target_dir = _kind_dir("fonts")
        os.makedirs(target_dir, exist_ok=True)
        stored_name = f"{aid}{ext}"
        target = os.path.join(target_dir, stored_name)
        tmp_path = os.path.join(target_dir, f".{uuid.uuid4().hex[:10]}.upload")
        if not _is_inside(target, target_dir) or not _is_inside(tmp_path, target_dir):
            raise AssetValidationError("Invalid font path.")
        display_name = ""
        try:
            with open(tmp_path, "wb") as fh:
                fh.write(data)
            font = ImageFont.truetype(tmp_path, 24)
            try:
                family, style = font.getname()
                parts = [p for p in (family, style) if p and p.strip()]
                display_name = " ".join(parts).strip()
            except Exception:
                display_name = ""
            if not display_name:
                display_name = os.path.splitext(name)[0]
            os.replace(tmp_path, target)
        except Exception as exc:
            for p in (tmp_path, target):
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
            raise AssetValidationError("Invalid or corrupted font file.") from exc
        index = _load_index_unlocked()
        record = {
            "asset_id": aid,
            "kind": "font",
            "name": display_name[:120],
            "filename": name,
            "format": ext.lstrip("."),
            "size_bytes": len(data),
            "url": f"/api/analyze/assets/fonts/{aid}/file",
            "builtin": False,
            "stored_filename": stored_name,
            "created_at": _now_iso(),
        }
        index["fonts"].append(record)
        _save_index_unlocked(index)
    return _public_record(record)


def delete_asset(kind: str, asset_id: str) -> None:
    raw_id = str(asset_id or "").strip()
    key = str(kind or "").strip().lower()
    if key in ("fonts", "font"):
        if raw_id.startswith("bundled:"):
            raise AssetValidationError("Bundled fonts cannot be deleted.")
        aid = _normalize_asset_id(raw_id)
        with _INDEX_LOCK:
            index = _load_index_unlocked()
            record, idx = _find_record(index, "fonts", aid)
            if record is None or idx is None:
                raise AssetNotFoundError("Asset not found.")
            stored = os.path.basename(str(record.get("stored_filename") or f"{aid}.{record.get('format') or 'ttf'}"))
            path = os.path.join(_kind_dir("fonts"), stored)
            if not _is_inside(path, _kind_dir("fonts")):
                raise AssetValidationError("Invalid asset path.")
            if os.path.isfile(path):
                os.remove(path)
            index["fonts"].pop(idx)
            _save_index_unlocked(index)
        return
    if key not in ("watermark", "watermarks", "sfx"):
        raise AssetValidationError("Unsupported asset kind.")
    index_key = _index_key(key)
    kind_key = "watermark" if index_key == "watermarks" else "sfx"
    aid = _normalize_asset_id(raw_id)
    with _INDEX_LOCK:
        index = _load_index_unlocked()
        record, idx = _find_record(index, index_key, aid)
        if record is None or idx is None:
            raise AssetNotFoundError("Asset not found.")
        stored_name = os.path.basename(str(record.get("stored_filename") or ""))
        path = os.path.join(_kind_dir(kind_key), stored_name)
        if not stored_name or not _is_inside(path, _kind_dir(kind_key)):
            raise AssetValidationError("Invalid asset path.")
        if os.path.isfile(path):
            os.remove(path)
        index[index_key].pop(idx)
        _save_index_unlocked(index)


def resolve_asset_file(kind: str, asset_id: str) -> Tuple[str, str]:
    key = str(kind or "").strip().lower()
    raw_id = str(asset_id or "").strip()
    if key in ("fonts", "font"):
        if raw_id.startswith("bundled:"):
            if raw_id not in _BUNDLED_BY_ID:
                raise AssetNotFoundError("Asset not found.")
            item = _BUNDLED_BY_ID[raw_id]
            font_root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "fonts")
            path = os.path.join(font_root, item["filename"])
            if not os.path.isfile(path):
                raise AssetNotFoundError("Asset not found.")
            return path, "font/ttf"
        aid = _normalize_asset_id(raw_id)
        with _INDEX_LOCK:
            record, _ = _find_record(_load_index_unlocked(), "fonts", aid)
        if not record:
            raise AssetNotFoundError("Asset not found.")
        stored = os.path.basename(str(record.get("stored_filename") or f"{aid}.{record.get('format') or 'ttf'}"))
        path = os.path.join(_kind_dir("fonts"), stored)
        if not _is_inside(path, _kind_dir("fonts")) or not os.path.isfile(path):
            raise AssetNotFoundError("Asset not found.")
        ext = os.path.splitext(stored)[1].lower()
        return path, _FONT_MIME.get(ext, "application/octet-stream")
    if key == "watermarks":
        key = "watermark"
    if key == "watermark":
        aid = _normalize_asset_id(raw_id)
        path = os.path.join(_kind_dir("watermark"), f"{aid}.png")
        with _INDEX_LOCK:
            record, _ = _find_record(_load_index_unlocked(), "watermark", aid)
        if not record or not _is_inside(path, _kind_dir("watermark")) or not os.path.isfile(path):
            raise AssetNotFoundError("Asset not found.")
        return path, "image/png"
    if key == "sfx":
        aid = _normalize_asset_id(raw_id)
        with _INDEX_LOCK:
            record, _ = _find_record(_load_index_unlocked(), "sfx", aid)
        if not record:
            raise AssetNotFoundError("Asset not found.")
        stored = os.path.basename(str(record.get("stored_filename") or ""))
        path = os.path.join(_kind_dir("sfx"), stored)
        if not stored or not _is_inside(path, _kind_dir("sfx")) or not os.path.isfile(path):
            raise AssetNotFoundError("Asset not found.")
        ext = os.path.splitext(stored)[1].lower()
        return path, _SFX_MIME.get(ext, "application/octet-stream")
    raise AssetValidationError("Unsupported asset kind.")

