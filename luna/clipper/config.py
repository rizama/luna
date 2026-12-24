# SPDX-License-Identifier: MIT
# This file is part of Luna's clip pipeline. See luna/clipper/LICENSE and
# THIRD_PARTY_NOTICES.md for the upstream notice.

import os
from typing import Dict, Optional
from urllib.parse import urlsplit, urlunsplit

from dotenv import load_dotenv

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
load_dotenv(os.path.join(ROOT_DIR, ".env"))

DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
DEFAULT_CLIP_LANGUAGE = "id"
SUPPORTED_CLIP_LANGUAGES = ("id", "en")
DEFAULT_STUDIO_BACKGROUND = "obsidian"
DEFAULT_NAV_LAYOUT = "side"
SUPPORTED_NAV_LAYOUTS = ("side", "top")
DEFAULT_UI_THEME = "dark"
SUPPORTED_UI_THEMES = ("dark", "light")
SUPPORTED_STUDIO_BACKGROUNDS = (
    "obsidian",
    "lunar-waves",
    "crimson-horizon",
    "emerald-horizon",
    "dark-horizon",
    "crimson-abyss",
    "emerald-abyss",
    "violet-abyss",
    "ocean-glow",
    "copper-forge",
    "stellar-mist",
    "cosmic-nebula",
    "prismatic-aurora",
)


def normalize_clip_language(value: Optional[str]) -> Optional[str]:
    """Return canonical 'id'/'en' for valid clip language aliases, or None otherwise."""
    raw = str(value or "").strip().lower()
    if raw in ("id", "indonesian", "indonesia", "bahasa indonesia"):
        return "id"
    if raw in ("en", "english", "inggris"):
        return "en"
    return None


def clip_language() -> str:
    """Preferred language ('id' or 'en') for AI-generated clip titles and captions."""
    return normalize_clip_language(os.getenv("CLIP_OUTPUT_LANGUAGE", "")) or DEFAULT_CLIP_LANGUAGE


def normalize_studio_background(value: Optional[str]) -> Optional[str]:
    """Return canonical studio background preset id, or None when unsupported."""
    raw = str(value or "").strip().lower()
    if raw in ("default", "minimal", "workspace", "none"):
        return DEFAULT_STUDIO_BACKGROUND
    if raw in SUPPORTED_STUDIO_BACKGROUNDS:
        return raw
    return None


def studio_background() -> str:
    """Active Studio background preset id (defaults to lightweight 'obsidian')."""
    return normalize_studio_background(os.getenv("STUDIO_BACKGROUND", "")) or DEFAULT_STUDIO_BACKGROUND


def normalize_nav_layout(value: Optional[str]) -> Optional[str]:
    """Return canonical navigation layout ('side' or 'top'), or None when invalid."""
    raw = str(value or "").strip().lower()
    if raw in SUPPORTED_NAV_LAYOUTS:
        return raw
    return None


def nav_layout() -> str:
    """Active navigation layout ('side' or 'top')."""
    return normalize_nav_layout(os.getenv("LUNA_NAV_LAYOUT", "")) or DEFAULT_NAV_LAYOUT


def normalize_ui_theme(value: Optional[str]) -> Optional[str]:
    """Return canonical UI theme ('dark' or 'light'), or None when invalid."""
    raw = str(value or "").strip().lower()
    if raw in SUPPORTED_UI_THEMES:
        return raw
    return None


def ui_theme() -> str:
    """Active UI theme ('dark' or 'light')."""
    return normalize_ui_theme(os.getenv("LUNA_UI_THEME", "")) or DEFAULT_UI_THEME


# Settings rewrites .env while the app is running, so these read os.getenv on
# every call instead of freezing the values at import time.
def gemini_model() -> str:
    return os.getenv("GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL


def antigravity_bin() -> str:
    return os.getenv("ANTIGRAVITY_BIN", "").strip()


def antigravity_model() -> str:
    return os.getenv("ANTIGRAVITY_MODEL", "").strip()


def antigravity_profile() -> str:
    return os.getenv("ANTIGRAVITY_PROFILE", "").strip() or "default"


def antigravity_timeout_s() -> int:
    raw = os.getenv("ANTIGRAVITY_TIMEOUT_S", "").strip()
    try:
        return max(10, int(raw)) if raw else 120
    except ValueError:
        return 120


def antigravity_data_root() -> str:
    root = os.getenv("ANTIGRAVITY_DATA_DIR", "").strip()
    if root:
        return os.path.expanduser(root)
    return os.path.join(ROOT_DIR, "output", "antigravity")


# Kept as groq_base_url()'s fallback: existing callers and tests still patch
# this module-level name.
GROQ_BASE_URL = os.getenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")


def groq_base_url() -> str:
    return (os.getenv("GROQ_BASE_URL", "").strip() or GROQ_BASE_URL).rstrip("/")


def groq_whisper_model() -> str:
    return os.getenv("GROQ_WHISPER_MODEL", "").strip() or "whisper-large-v3-turbo"


DEFAULT_ELEVENLABS_BASE_URL = "https://api.elevenlabs.io"
DEFAULT_ELEVENLABS_STT_MODEL = "scribe_v3"


def elevenlabs_base_url() -> str:
    return (os.getenv("ELEVENLABS_BASE_URL", "").strip() or DEFAULT_ELEVENLABS_BASE_URL).rstrip("/")


def elevenlabs_stt_model() -> str:
    return os.getenv("ELEVENLABS_STT_MODEL", "").strip() or DEFAULT_ELEVENLABS_STT_MODEL


def local_whisper_model() -> str:
    return os.getenv("LOCAL_WHISPER_MODEL", "").strip() or "base"


def resolve_local_whisper_model(duration_s: Optional[float] = None, device: str = "cpu") -> str:
    """Pick default Whisper model by hardware and duration (CUDA -> 'medium', CPU <=90m -> 'small', long CPU -> 'base')."""
    explicit = os.getenv("LOCAL_WHISPER_MODEL", "").strip()
    if explicit:
        return explicit
    if str(device or "").strip().lower() == "cuda":
        return "medium"
    if duration_s is not None and 0.0 < float(duration_s) <= 5400.0:
        return "small"
    return "base"


SUPPORTED_WHISPER_DEVICES = ("auto", "cpu", "cuda")


def normalize_whisper_device(value: Optional[str]) -> Optional[str]:
    """Return canonical Local Whisper device ('auto', 'cpu' or 'cuda'), or None when invalid."""
    raw = str(value or "").strip().lower()
    return raw if raw in SUPPORTED_WHISPER_DEVICES else None


def local_whisper_device() -> str:
    return normalize_whisper_device(os.getenv("LOCAL_WHISPER_DEVICE")) or "auto"


def local_output_dir() -> str:
    raw = os.getenv("LOCAL_OUTPUT_DIR", "output").strip()
    if "=" in raw or not raw:
        raw = "output"
    return raw


# VAD (Voice Activity Detection) settings for faster-whisper.
# Disabled by default because VAD is too aggressive on mixed speech/music content.
def local_whisper_vad_filter() -> bool:
    return os.getenv("LOCAL_WHISPER_VAD_FILTER", "false").strip().lower() == "true"


# Match faster-whisper defaults when VAD is enabled
DEFAULT_WHISPER_VAD_PARAMETERS = {
    "threshold": 0.5,
    "min_speech_duration_ms": 250,
    "max_speech_duration_s": float("inf"),
    "min_silence_duration_ms": 2000,
    "speech_pad_ms": 400,
}


def local_whisper_vad_parameters() -> dict:
    raw = os.getenv("LOCAL_WHISPER_VAD_PARAMETERS", "").strip()
    if not raw:
        return dict(DEFAULT_WHISPER_VAD_PARAMETERS)
    import json
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else dict(DEFAULT_WHISPER_VAD_PARAMETERS)
    except (ValueError, TypeError):
        return dict(DEFAULT_WHISPER_VAD_PARAMETERS)

TRANSCRIBE_PROVIDER_LABELS = {
    "auto": "Auto (YouTube Captions First)",
    "youtube": "YouTube Captions Only (Free)",
    "groq": "Groq Cloud Whisper",
    "gemini": "Gemini AI",
    "whisper": "Faster-Whisper Local",
    "elevenlabs": "ElevenLabs Scribe",
}


def transcribe_provider() -> str:
    """Return active transcription provider ('auto', 'youtube', 'groq', 'gemini', 'elevenlabs', or 'whisper')."""
    return os.getenv("LOCAL_TRANSCRIBE_PROVIDER", "").strip().lower() or "auto"


def transcribe_provider_label() -> str:
    provider = transcribe_provider()
    return TRANSCRIBE_PROVIDER_LABELS.get(provider, provider)


def free_fast_mode() -> bool:
    """Return True when Free & Fast Mode (Local + YouTube captions + Fast Partial) is enabled."""
    return os.getenv("FREE_FAST_MODE", "").strip().lower() in ("1", "true", "yes", "on")


def default_fast_partial() -> bool:
    """Return persistent default for Fast Partial (always True while Free & Fast Mode is active)."""
    if free_fast_mode():
        return True
    raw = os.getenv("FAST_PARTIAL_DEFAULT", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


# These read the environment on each call so a Settings save applies to the next job.
# `or` also covers the blank values .env files carry: the SDK would use "" as a literal base URL.
def llm_provider() -> str:
    """LLM_PROVIDER wins. Left blank, default to Gemini for fresh/Gemini-only setups, or OpenAI if OPENAI_API_KEY is set."""
    configured = os.getenv("LLM_PROVIDER", "").strip().lower()
    if configured:
        return configured
    if os.getenv("OPENAI_API_KEY", "").strip():
        return "openai"
    return "gemini"


def openai_base_url() -> str:
    return (os.getenv("OPENAI_BASE_URL", "").strip() or DEFAULT_OPENAI_BASE_URL).rstrip("/")


def openai_model() -> str:
    return os.getenv("OPENAI_MODEL", "").strip() or DEFAULT_OPENAI_MODEL


def require_openai_key() -> str:
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "OPENAI_API_KEY is not set. Add a key for your OpenAI-compatible provider in Settings or .env."
        )
    return api_key


def require_gemini_key() -> str:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not set. Add it in Settings or .env, or choose another provider.")
    return api_key


def require_groq_key() -> str:
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "GROQ_API_KEY is not set. Add it in Settings or .env, or set LOCAL_TRANSCRIBE_PROVIDER=whisper."
        )
    return api_key


def require_elevenlabs_key() -> str:
    api_key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "ELEVENLABS_API_KEY is not set. Add it in Settings or .env, or choose another transcription provider."
        )
    return api_key


def llm_concurrency() -> int:
    """Parallel Stage 1 window workers (default 1 for Gemini Free Tier 5 RPM; clamped 1..8)."""
    raw = os.getenv("LLM_CONCURRENCY", "").strip()
    if not raw:
        return 1
    try:
        return max(1, min(8, int(raw)))
    except ValueError:
        return 1


def llm_min_interval_s() -> float:
    """Minimum interval in seconds between live LLM requests (set to 12 for Gemini Free Tier 5 RPM)."""
    raw = os.getenv("LLM_MIN_INTERVAL_S", "").strip()
    if not raw:
        return 0.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 0.0


# Optional proxy for everything Luna fetches from the video platforms. Calls to AI
# providers do not use it.
_SUPPORTED_PROXY_SCHEMES = ("http", "https", "socks4", "socks4a", "socks5", "socks5h")
PROXY_PASSWORD_MASK = "****"


def normalize_proxy_url(value: Optional[str]) -> Optional[str]:
    """Return a cleaned proxy URL, "" to clear it, or None when the value is not a usable proxy."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if len(raw) > 512 or any(ch.isspace() for ch in raw):
        return None
    try:
        parts = urlsplit(raw)
        parts.port  # raises ValueError when the port is not a number in range
    except ValueError:
        return None
    if parts.scheme.lower() not in _SUPPORTED_PROXY_SCHEMES or not parts.hostname:
        return None
    if parts.scheme.lower() == "socks5":
        # requests resolves names locally for socks5://, which fails when the ISP blocks by DNS.
        # yt-dlp already treats it as socks5h://, so do the same everywhere.
        return "socks5h" + raw[len("socks5"):]
    return raw


def network_proxy() -> str:
    """Proxy URL from LUNA_PROXY, or "" for a direct connection."""
    return normalize_proxy_url(os.getenv("LUNA_PROXY", "")) or ""


def requests_proxies() -> Optional[Dict[str, str]]:
    """The proxy as a ``proxies=`` argument for requests, or None for a direct connection."""
    proxy = network_proxy()
    return {"http": proxy, "https": proxy} if proxy else None


def is_socks_proxy() -> bool:
    return network_proxy().lower().startswith("socks")


def mask_proxy_url(value: str) -> str:
    """Hide a proxy password before the URL is shown in the UI."""
    raw = str(value or "").strip()
    try:
        parts = urlsplit(raw)
    except ValueError:
        return ""
    if not parts.password:
        return raw
    host = parts.netloc.rpartition("@")[2]
    return urlunsplit(parts._replace(netloc=f"{parts.username or ''}:{PROXY_PASSWORD_MASK}@{host}"))


def _env_enabled(name: str) -> bool:
    return os.getenv(name, "").strip().lower() not in ("0", "off", "false", "no")


def stream_signals_enabled() -> bool:
    """Chat replay and donation signals for finished livestreams (LUNA_STREAM_SIGNALS=off disables them)."""
    return _env_enabled("LUNA_STREAM_SIGNALS")


def mediashare_ocr_enabled() -> bool:
    """Read on-screen alerts when RapidOCR is installed (LUNA_MEDIASHARE_OCR=off disables it)."""
    return _env_enabled("LUNA_MEDIASHARE_OCR")
