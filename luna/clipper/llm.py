# SPDX-License-Identifier: MIT
# This file is part of Luna's clip pipeline. See luna/clipper/LICENSE and
# THIRD_PARTY_NOTICES.md for the upstream notice.

"""Clip ranking through an OpenAI-compatible endpoint or Gemini."""
import re
import threading
import time
from typing import Dict, Optional

from .config import (
    gemini_model,
    llm_min_interval_s,
    llm_provider,
    openai_base_url,
    openai_model,
    require_gemini_key,
    require_openai_key,
)

# Default HTTP timeouts (ms) for google-genai so hung 504/overload calls fail fast instead of stalling 10+ minutes.
GEMINI_TEXT_TIMEOUT_MS = 45_000
GEMINI_AUDIO_TIMEOUT_MS = 120_000
GEMINI_MAX_OUTPUT_TOKENS = 16_384
GEMINI_THINKING_BUDGET = 4096
GEMINI_THINKING_LEVEL = "MEDIUM"


def _thinking_config_for_model(model_name: str) -> Dict:
    if "gemini-3" in (model_name or "").lower():
        return {"thinking_level": GEMINI_THINKING_LEVEL}
    return {"thinking_budget": GEMINI_THINKING_BUDGET}


def build_gemini_json_config(model_name: Optional[str] = None) -> Dict:
    """Build Gemini JSON generation config with controlled thinking headroom inside 16k output tokens."""
    eff_model = model_name or gemini_model()
    return {
        "temperature": 0.2,
        "response_mime_type": "application/json",
        "max_output_tokens": GEMINI_MAX_OUTPUT_TOKENS,
        "thinking_config": _thinking_config_for_model(eff_model),
    }


def _config_for_model(config, model_name: str):
    if isinstance(config, dict) and "thinking_config" in config:
        updated = dict(config)
        updated["thinking_config"] = _thinking_config_for_model(model_name)
        return updated
    return config


def gemini_timeout_ms_for_prompt(prompt: str) -> int:
    """Scale Gemini HTTP timeout with prompt size so large multi-minute windows do not 504."""
    n_chars = len(prompt or "")
    if n_chars <= 24_000:
        return 90_000
    if n_chars <= 70_000:
        return 240_000
    return 300_000

_LLM_RATE_LOCK = threading.Lock()
_LAST_LLM_CALL_AT: Optional[float] = None
_LLM_META_TLS = threading.local()


def reset_llm_rate_limiter() -> None:
    """Reset global live-LLM call pacing state (useful in tests)."""
    global _LAST_LLM_CALL_AT
    with _LLM_RATE_LOCK:
        _LAST_LLM_CALL_AT = None


def get_last_llm_meta() -> Dict:
    """Return metadata recorded from this thread's most recent Gemini call."""
    return dict(getattr(_LLM_META_TLS, "last_meta", None) or {})


def reset_last_llm_meta() -> None:
    """Clear this thread's last LLM call metadata so skipped stages cannot double-count."""
    _LLM_META_TLS.last_meta = {}


def _interruptible_sleep(seconds: float, cancel_event: Optional[threading.Event] = None) -> None:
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


def _enforce_llm_rate_limit(cancel_event: Optional[threading.Event] = None) -> None:
    global _LAST_LLM_CALL_AT
    min_interval = llm_min_interval_s()
    with _LLM_RATE_LOCK:
        if min_interval > 0.0 and _LAST_LLM_CALL_AT is not None:
            wait_s = min_interval - (time.monotonic() - _LAST_LLM_CALL_AT)
            if wait_s > 0.0:
                _interruptible_sleep(wait_s, cancel_event=cancel_event)
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("CANCELLED_BY_USER")
        _LAST_LLM_CALL_AT = time.monotonic()


class GeminiFallbackExhaustedError(RuntimeError):
    """Raised when every Gemini model in the fallback cascade has already failed."""

# Some self-hosted OpenAI-compatible endpoints return 400 for response_format.
# Track rejections per base URL so switching endpoints re-enables JSON mode automatically.
_OPENAI_JSON_MODE_REJECTED_URLS: set[str] = set()


def _response_format_rejected(exc: Exception) -> bool:
    """True when an endpoint refuses response_format itself, not the request."""
    if isinstance(exc, TypeError):
        return True
    message = str(exc).lower()
    return "response_format" in message or "json_object" in message


def _is_non_retryable_gemini_client_error(exc: Exception, err_str: str) -> bool:
    """True for authentication/permission/bad-request HTTP status codes (400/401/403)."""
    status_code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if isinstance(status_code, int):
        return status_code in (400, 401, 403)
    low = err_str.lower()
    return any(
        tok in low
        for tok in (
            "invalid_argument",
            "permission_denied",
            "unauthenticated",
            "api_key_invalid",
            "api key not valid",
            "status=400",
            "status=401",
            "status=403",
            "400 invalid_argument",
            "401 unauthenticated",
            "403 permission_denied",
        )
    )


def call_openai_llm(prompt: str, cancel_event: Optional[threading.Event] = None) -> str:
    from openai import OpenAI  # imported here because it adds about 0.3 s to app startup

    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("CANCELLED_BY_USER")
    _enforce_llm_rate_limit(cancel_event=cancel_event)
    base_url = openai_base_url()
    client = OpenAI(api_key=require_openai_key(), base_url=base_url, timeout=60, max_retries=2)
    request = {
        "model": openai_model(),
        "temperature": 0.25,
        "messages": [{"role": "user", "content": prompt}],
    }
    if base_url not in _OPENAI_JSON_MODE_REJECTED_URLS:
        try:
            response = client.chat.completions.create(**request, response_format={"type": "json_object"})
            return response.choices[0].message.content or ""
        except Exception as e:
            if not _response_format_rejected(e):
                raise
            _OPENAI_JSON_MODE_REJECTED_URLS.add(base_url)
            print(
                f"[llm/openai] endpoint rejected response_format ({e}), continuing without JSON mode",
                flush=True,
            )
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("CANCELLED_BY_USER")
    response = client.chat.completions.create(**request)
    return response.choices[0].message.content or ""


GEMINI_FALLBACK_MODELS = (
    "gemini-3.8-flash",
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
)
_GEMINI_UNSUPPORTED_MODEL_TOKENS = ("tts", "image", "embedding", "live", "native-audio", "veo", "imagen", "omni")


def build_gemini_client(api_key: str, *, timeout_ms: int = GEMINI_TEXT_TIMEOUT_MS):
    """Create a google-genai Client with an explicit HTTP timeout and SDK retries disabled.

    Disabling hidden SDK retries (attempts=1) keeps failover under our cascade's control
    instead of multiplying 5x SDK retries across every model and highlight window.
    """
    try:
        from google import genai  # type: ignore
        from google.genai import types as genai_types  # type: ignore
    except ImportError as e:
        raise RuntimeError(
            "google-genai is required for LLM_PROVIDER=gemini. Install it with:\n"
            "    pip install -r requirements.txt"
        ) from e

    try:
        http_options = genai_types.HttpOptions(
            timeout=timeout_ms,
            retry_options=genai_types.HttpRetryOptions(attempts=1),
        )
        return genai.Client(api_key=api_key, http_options=http_options)
    except Exception:
        return genai.Client(api_key=api_key)


_GEMINI_QUOTA_COOLDOWN_SECONDS = 1800.0
_GEMINI_QUOTA_COOLDOWNS: Dict[str, float] = {}
_GEMINI_QUOTA_LOCK = threading.Lock()
_RETRY_DELAY_SECS_RE = re.compile(r"retrydelay['\"]?\s*[:=]\s*['\"]?(\d+)s", re.IGNORECASE)
_RETRY_IN_SECS_RE = re.compile(r"retry\s+in\s+(\d+(?:\.\d+)?)\s*s\b", re.IGNORECASE)
_RETRY_HOURS_RE = re.compile(r"retry\s+in\s+\d+h", re.IGNORECASE)


def _parse_retry_delay_seconds(err_str: str) -> Optional[float]:
    m = _RETRY_DELAY_SECS_RE.search(err_str)
    if m:
        return float(m.group(1))
    m2 = _RETRY_IN_SECS_RE.search(err_str)
    if m2:
        return float(m2.group(1))
    return None


def reset_gemini_quota_cooldowns() -> None:
    """Clear in-memory daily-quota model cooldowns (useful for tests or after API key update)."""
    with _GEMINI_QUOTA_LOCK:
        _GEMINI_QUOTA_COOLDOWNS.clear()


def _mark_gemini_model_quota_exhausted(model_name: str) -> None:
    with _GEMINI_QUOTA_LOCK:
        _GEMINI_QUOTA_COOLDOWNS[model_name] = time.monotonic() + _GEMINI_QUOTA_COOLDOWN_SECONDS


def _is_gemini_model_in_quota_cooldown(model_name: str) -> bool:
    now = time.monotonic()
    with _GEMINI_QUOTA_LOCK:
        exp = _GEMINI_QUOTA_COOLDOWNS.get(model_name)
        if exp is None:
            return False
        if now >= exp:
            _GEMINI_QUOTA_COOLDOWNS.pop(model_name, None)
            return False
        return True


def _is_daily_quota_exhausted_error(err_str: str) -> bool:
    """True when Gemini returns a 429 daily/free-tier quota exhaustion rather than a short spike."""
    low = err_str.lower()
    if "429" not in low and "resource_exhausted" not in low:
        return False
    if any(
        tok in low
        for tok in (
            "perday",
            "per_day",
            "per day",
            "freetier",
            "free_tier",
            "free tier",
            "daily",
        )
    ):
        return True
    if _RETRY_HOURS_RE.search(err_str):
        return True
    m = _RETRY_DELAY_SECS_RE.search(err_str)
    if m and int(m.group(1)) >= 120:
        return True
    return False


def _is_transient_gemini_error(err_str: str) -> bool:
    """True for temporary spikes (503/504/timeout/per-minute 429), excluding daily quota exhaustion."""
    if _is_daily_quota_exhausted_error(err_str):
        return False
    low = err_str.lower()
    return any(
        tok in low
        for tok in (
            "503",
            "unavailable",
            "504",
            "deadline_exceeded",
            "deadline expired",
            "429",
            "resource_exhausted",
            "timeout",
            "timed out",
        )
    )


def _discover_gemini_flash_models(client, excluded: set) -> list[str]:
    """Query active generateContent Flash models as a last-resort fallback on 404/503."""
    found = []
    try:
        for m in client.models.list():
            name = (getattr(m, "name", None) or "").removeprefix("models/")
            if not name or name in excluded or "flash" not in name.lower():
                continue
            if any(tok in name.lower() for tok in _GEMINI_UNSUPPORTED_MODEL_TOKENS):
                continue
            actions = getattr(m, "supported_actions", None) or []
            if actions and "generateContent" not in actions:
                continue
            found.append(name)
    except Exception:
        return []
    # Prefer stable flash models over preview variants, newest version first.
    stable = sorted((n for n in found if "preview" not in n.lower()), reverse=True)
    previews = sorted((n for n in found if "preview" in n.lower()), reverse=True)
    return (stable + previews)[:3]


def gemini_generate_with_fallback(
    client,
    *,
    contents,
    config,
    log_prefix: str = "[llm/gemini]",
    cancel_event: Optional[threading.Event] = None,
):
    """Call Gemini generate_content with fast model failover on 503/504/429/timeout and 404 discovery."""
    models_to_try = []
    cooled_models = []
    for m in (gemini_model(), *GEMINI_FALLBACK_MODELS):
        if m and m not in models_to_try and m not in cooled_models:
            if _is_gemini_model_in_quota_cooldown(m):
                cooled_models.append(m)
            else:
                models_to_try.append(m)
    # Try healthy models first; keep cooled-down daily-quota models only as last-resort tail.
    models_to_try.extend(cooled_models)

    transient_err = None
    last_err = None
    transient_models = []
    discovered_added = False
    idx = 0

    def _check_cancel():
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("CANCELLED_BY_USER")

    # Pass 1: try each model once so 503/504 spikes or daily 429 fail over immediately to a healthy model.
    while idx < len(models_to_try):
        _check_cancel()
        model_name = models_to_try[idx]
        idx += 1
        call_cfg = _config_for_model(config, model_name)
        try:
            print(f"{log_prefix} requesting model={model_name} (attempt 1)...", flush=True)
            response = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=call_cfg,
            )
            if response and getattr(response, "text", None):
                return response
            last_err = RuntimeError(f"Empty response from model={model_name}")
        except Exception as e:
            if str(e) == "CANCELLED_BY_USER":
                raise
            err_str = str(e)
            last_err = e
            print(f"{log_prefix} model={model_name} attempt 1 failed: {err_str}", flush=True)
            if _is_non_retryable_gemini_client_error(e, err_str):
                if (
                    isinstance(call_cfg, dict)
                    and "thinking_config" in call_cfg
                    and "thinking" in err_str.lower()
                ):
                    no_think_cfg = {k: v for k, v in call_cfg.items() if k != "thinking_config"}
                    print(
                        f"{log_prefix} model={model_name} rejected thinking_config; retrying without it...",
                        flush=True,
                    )
                    try:
                        response = client.models.generate_content(
                            model=model_name,
                            contents=contents,
                            config=no_think_cfg,
                        )
                        if response and getattr(response, "text", None):
                            return response
                        last_err = RuntimeError(f"Empty response from model={model_name}")
                        continue
                    except Exception as retry_exc:
                        if str(retry_exc) == "CANCELLED_BY_USER":
                            raise
                        e = retry_exc
                        err_str = str(retry_exc)
                        last_err = retry_exc
                        if _is_non_retryable_gemini_client_error(retry_exc, err_str):
                            raise retry_exc
                else:
                    raise e
            if _is_daily_quota_exhausted_error(err_str):
                _mark_gemini_model_quota_exhausted(model_name)
            else:
                low = err_str.lower()
                is_rpm_429 = "429" in low or "resource_exhausted" in low
                delay_s = _parse_retry_delay_seconds(err_str) if is_rpm_429 else None
                if is_rpm_429 and delay_s is not None and 0.0 < delay_s <= 65.0:
                    print(
                        f"{log_prefix} model={model_name} per-minute 429; sleeping {delay_s:.1f}s "
                        "and retrying same model once...",
                        flush=True,
                    )
                    _interruptible_sleep(delay_s, cancel_event=cancel_event)
                    try:
                        response = client.models.generate_content(
                            model=model_name,
                            contents=contents,
                            config=call_cfg,
                        )
                        if response and getattr(response, "text", None):
                            return response
                        last_err = RuntimeError(f"Empty response from model={model_name}")
                    except Exception as retry_exc:
                        if str(retry_exc) == "CANCELLED_BY_USER":
                            raise
                        r_err = str(retry_exc)
                        last_err = retry_exc
                        print(f"{log_prefix} model={model_name} same-model 429 retry failed: {r_err}", flush=True)
                        if _is_non_retryable_gemini_client_error(retry_exc, r_err):
                            raise retry_exc
                        if _is_daily_quota_exhausted_error(r_err):
                            _mark_gemini_model_quota_exhausted(model_name)
                        elif _is_transient_gemini_error(r_err):
                            transient_err = retry_exc
                            transient_models.append(model_name)
                elif _is_transient_gemini_error(err_str):
                    transient_err = e
                    transient_models.append(model_name)
        if idx == len(models_to_try) and not discovered_added:
            discovered_added = True
            for extra in _discover_gemini_flash_models(client, set(models_to_try)):
                if not _is_gemini_model_in_quota_cooldown(extra):
                    models_to_try.append(extra)

    # Pass 2: retry ONLY true transient spike models (503/504/RPM), never daily-quota-exhausted 429 models.
    if transient_models:
        _check_cancel()
        time.sleep(2)
        for model_name in transient_models[:3]:
            _check_cancel()
            call_cfg = _config_for_model(config, model_name)
            try:
                print(f"{log_prefix} retrying model={model_name} (attempt 2)...", flush=True)
                response = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=call_cfg,
                )
                if response and getattr(response, "text", None):
                    return response
            except Exception as e:
                if str(e) == "CANCELLED_BY_USER":
                    raise
                err_str = str(e)
                if _is_daily_quota_exhausted_error(err_str):
                    _mark_gemini_model_quota_exhausted(model_name)
                else:
                    transient_err = e
                last_err = e
                print(f"{log_prefix} model={model_name} attempt 2 failed: {err_str}", flush=True)
                if _is_non_retryable_gemini_client_error(e, err_str):
                    raise e

    final_err = transient_err or last_err or RuntimeError("Failed to generate content from Gemini API.")
    raise GeminiFallbackExhaustedError(str(final_err)) from final_err


def call_gemini_llm(prompt: str, cancel_event: Optional[threading.Event] = None) -> str:
    """Gemini backend with dynamic timeout and fast model failover for 503/504/429 spikes."""
    _enforce_llm_rate_limit(cancel_event=cancel_event)
    _LLM_META_TLS.last_meta = {}
    client = build_gemini_client(require_gemini_key(), timeout_ms=gemini_timeout_ms_for_prompt(prompt))
    response = gemini_generate_with_fallback(
        client,
        contents=prompt,
        config=build_gemini_json_config(),
        log_prefix="[llm/gemini]",
        cancel_event=cancel_event,
    )
    model_used = getattr(response, "model_version", None) or gemini_model()
    finish_reason = None
    cands = getattr(response, "candidates", None) or []
    if cands:
        fr = getattr(cands[0], "finish_reason", None)
        finish_reason = getattr(fr, "name", None) or (str(fr) if fr is not None else None)
    usage = getattr(response, "usage_metadata", None)
    _LLM_META_TLS.last_meta = {
        "model_used": model_used,
        "finish_reason": finish_reason,
        "input_tokens": getattr(usage, "prompt_token_count", None) if usage is not None else None,
        "output_tokens": getattr(usage, "candidates_token_count", None) if usage is not None else None,
        "thoughts_tokens": getattr(usage, "thoughts_token_count", None) if usage is not None else None,
        "total_tokens": getattr(usage, "total_token_count", None) if usage is not None else None,
    }
    return response.text or ""


def call_llm(prompt: str, cancel_event: Optional[threading.Event] = None) -> str:
    provider = llm_provider()
    if provider == "openai":
        return call_openai_llm(prompt, cancel_event=cancel_event)
    if provider == "gemini":
        return call_gemini_llm(prompt, cancel_event=cancel_event)
    if provider == "antigravity":
        from .antigravity_acp import complete
        from .config import antigravity_model, antigravity_timeout_s
        _LLM_META_TLS.last_meta = {}
        usage_out: Dict = {}
        eff_timeout = max(antigravity_timeout_s(), gemini_timeout_ms_for_prompt(prompt) // 1000)
        text = complete(
            prompt,
            cancel_event=cancel_event,
            model=antigravity_model() or None,
            timeout_s=eff_timeout,
            usage_out=usage_out,
        )
        if usage_out:
            _LLM_META_TLS.last_meta = usage_out
        return text
    raise RuntimeError(f"Unknown LLM_PROVIDER={provider!r}. Use 'openai', 'gemini', or 'antigravity'.")
